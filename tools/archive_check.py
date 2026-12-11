#!/usr/bin/env python3
"""持久收卷 / 封存定版 / 在线回收 的端到端验收。

覆盖：
1. 只有正面时封存报缺面；
2. 截断/坏魔数/条带越界/IFD 成环整批退回，已收纸面不变；
3. 样卷 32 纸 × 正背 64 页（64 MiB）收卷并封存 v1，逐页校验条带字节；
4. 8 个单面重扫批、共 64 页 × 1 MiB（64 MiB）逐批收卷，每两批封一版；
5. 补交换面后再封一版：共 6 版，旧版重新下载与封存时逐字节相同；
6. 在途下载期间作废该版并回收：下载仍收完原卷，数据目录 ≤ 96 MiB；
7. 回收后收卷/封存照常生效，有效版下载不变。

用法：
  python3 tools/archive_check.py --base-url http://127.0.0.1:8000 \
      --sample-dir /tmp/sample_arch --archive-dir /tmp/archive
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.tiff import scan_tiff  # noqa: E402

MAX_DATA_BYTES = 96 * 1024 * 1024


# ---------------------------------------------------------------- HTTP 辅助


def multipart(fields: dict[str, str], files: dict[str, str]) -> tuple[bytes, str]:
    boundary = "----archive-check-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")
    for name, path in files.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"; '
            f'filename="{os.path.basename(path)}"\r\n\r\n'.encode()
        )
        with open(path, "rb") as fp:
            chunks.append(fp.read())
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), boundary


def _request(req: urllib.request.Request):
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def post_multipart(base: str, path: str, fields: dict[str, str], files: dict[str, str]):
    body, boundary = multipart(fields, files)
    return _request(
        urllib.request.Request(
            base.rstrip("/") + path,
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(body)),
            },
            method="POST",
        )
    )


def post_form(base: str, path: str, fields: dict[str, str]):
    data = urllib.parse.urlencode(fields).encode()
    return _request(
        urllib.request.Request(
            base.rstrip("/") + path,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Content-Length": str(len(data)),
            },
            method="POST",
        )
    )


def get(base: str, path: str):
    return _request(urllib.request.Request(base.rstrip("/") + path))


def seal(base: str) -> str:
    status, payload, _ = post_form(base, "/archive/seal", {})
    assert status == 200, payload[:400]
    match = re.search(rb"v\d{6,}", payload)
    assert match, payload[:400]
    return match.group(0).decode()


def upload(base: str, path: str, side: str, numbers: list[int]):
    return post_multipart(
        base,
        "/archive/batch",
        {"side": side, "numbers": " ".join(map(str, numbers))},
        {"tiff_file": path},
    )


# ---------------------------------------------------------------- 字节核对


def tree_bytes(root: str) -> int:
    total = 0
    for base, _dirs, files in os.walk(root):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def strip_digest(fp, page) -> str:
    fp.seek(page.strip_offset)
    h = hashlib.sha256()
    remaining = page.strip_byte_count
    while remaining:
        chunk = fp.read(min(64 * 1024, remaining))
        if not chunk:
            raise EOFError("条带被截断")
        h.update(chunk)
        remaining -= len(chunk)
    return h.hexdigest()


class Sources:
    """记录每个（纸号, 面）最后一次收卷对应的源文件页。"""

    def __init__(self) -> None:
        self.map: dict[tuple[int, str], tuple[str, object]] = {}

    def add(self, side: str, path: str, numbers: list[int]) -> None:
        with open(path, "rb") as fp:
            pages = scan_tiff(fp, os.path.getsize(path))
        assert len(pages) == len(numbers), f"{path} 页数与纸号数不符"
        for index, number in enumerate(numbers):
            self.map[(number, side)] = (path, pages[index])

    def digest(self, paper: int, side: str) -> str:
        path, page = self.map[(paper, side)]
        with open(path, "rb") as fp:
            return strip_digest(fp, page)


def verify_version(base: str, version: str, sources: Sources) -> bytes:
    """下载版本并按“纸号升序、先正后背”逐页核对条带字节。"""
    status, payload, headers = get(base, f"/versions/download?version={version}")
    assert status == 200, payload[:300]
    assert headers.get("Content-Type", "").startswith("image/tiff")
    path = os.path.join("/tmp", f"{version}-check.tif")
    with open(path, "wb") as out:
        out.write(payload)
    with open(path, "rb") as fp:
        pages = scan_tiff(fp, os.path.getsize(path))
        papers = sorted({paper for paper, _side in sources.map})
        assert len(pages) == len(papers) * 2, (
            f"{version} 页数 {len(pages)} != {len(papers) * 2}"
        )
        for i, page in enumerate(pages):
            paper = papers[i // 2]
            side = "front" if i % 2 == 0 else "back"
            assert strip_digest(fp, page) == sources.digest(paper, side), (
                f"{version} 第 {i + 1} 页（纸号 {paper} {side}）条带字节不符"
            )
    return payload


def inflight_download(base: str, version: str, after_headers, before_finish) -> bytes:
    """分两段读取下载：首段后执行回调（作废+回收），再收完剩余字节。"""
    parts = urlsplit(base)
    conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=300)
    conn.request("GET", f"/versions/download?version={version}")
    resp = conn.getresponse()
    assert resp.status == 200, resp.read()[:300]
    body = bytearray()
    chunk = resp.read(256 * 1024)
    body.extend(chunk)
    after_headers()
    while True:
        chunk = resp.read(512 * 1024)
        if not chunk:
            break
        body.extend(chunk)
    conn.close()
    before_finish()
    return bytes(body)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--sample-dir", default="/tmp/sample_arch")
    ap.add_argument("--archive-dir", default="/tmp/archive")
    args = ap.parse_args()

    vol_dir = os.path.join(args.sample_dir, "volume")
    rescan_dir = os.path.join(args.sample_dir, "rescan")
    broken_dir = os.path.join(args.sample_dir, "broken")
    swap_dir = os.path.join(args.sample_dir, "swap")
    volume = json.load(open(os.path.join(vol_dir, "manifest.json"), encoding="utf-8"))
    rescan = json.load(open(os.path.join(rescan_dir, "manifest.json"), encoding="utf-8"))
    broken = json.load(open(os.path.join(broken_dir, "manifest.json"), encoding="utf-8"))
    swap = json.load(open(os.path.join(swap_dir, "manifest.json"), encoding="utf-8"))
    sources = Sources()

    # 1) 只有正面时封存报缺面
    status, payload, _ = upload(
        args.base_url, os.path.join(broken_dir, "good.tif"), "front", [1, 2]
    )
    assert status == 200, payload[:300]
    status, payload, _ = post_form(args.base_url, "/archive/seal", {})
    assert status == 400 and "缺面".encode() in payload, payload[:300]
    print("✓ 存在缺面时封存被拒绝并报缺面")

    # 2) 坏样整批退回，状态不变
    before = get(args.base_url, "/archive/state")[1]
    for case in broken["cases"].values():
        status, payload, _ = upload(
            args.base_url, os.path.join(broken_dir, case["file"]), "front", [1, 2]
        )
        assert status == 400, f"{case['file']} 未被拒绝：{status}"
        assert case["expect"].encode() in payload, (
            f"{case['file']} 错误提示缺少“{case['expect']}”"
        )
    after = get(args.base_url, "/archive/state")[1]
    assert before == after, "坏样退批后已收纸面被改动"
    print("✓ 截断/坏魔数/条带越界/IFD 成环整批退回，已收纸面不动")

    # 3) 样卷正、背两面各 32 页收卷（覆盖前面的临时纸号 1、2）
    for side in ("front", "back"):
        numbers = volume[side]["paper_numbers"]
        path = os.path.join(vol_dir, f"{side}.tif")
        status, payload, _ = upload(args.base_url, path, side, numbers)
        assert status == 200, payload[:300]
        sources.add(side, path, numbers)
    print("✓ 样卷正/背两面各 32 页已收卷（共 64 MiB）")

    versions = [seal(args.base_url)]
    payloads = {versions[0]: verify_version(args.base_url, versions[0], sources)}
    print(f"✓ {versions[0]} 封存并校验：纸号升序、先正后背，条带字节与源页一致")

    # 4) 8 个单面重扫批 (64 × 1 MiB)，每两批封一版
    for index, batch in enumerate(rescan["batches"], start=1):
        path = os.path.join(rescan_dir, batch["file"])
        status, payload, _ = upload(
            args.base_url, path, batch["side"], batch["paper_numbers"]
        )
        assert status == 200, payload[:300]
        sources.add(batch["side"], path, batch["paper_numbers"])
        if index % 2 == 0:
            version = seal(args.base_url)
            versions.append(version)
            payloads[version] = verify_version(args.base_url, version, sources)
    assert len(versions) == 5
    print(
        f"✓ 8 个单面重扫批共 {rescan['total_pages']} 页 × 1 MiB 收卷，"
        f"封存 {versions[1]}..{versions[-1]} 各版校验通过"
    )

    # 5) 补交换面 → 第 6 版；旧版字节不变
    swap_path = os.path.join(swap_dir, swap["file"])
    status, payload, _ = upload(
        args.base_url, swap_path, swap["side"], swap["paper_numbers"]
    )
    assert status == 200, payload[:300]
    sources.add(swap["side"], swap_path, swap["paper_numbers"])
    versions.append(seal(args.base_url))
    assert len(versions) == 6
    payloads[versions[-1]] = verify_version(args.base_url, versions[-1], sources)
    status, again, _ = get(args.base_url, f"/versions/download?version={versions[0]}")
    assert status == 200 and again == payloads[versions[0]], "补交换面后旧版字节被改动"
    print(f"✓ 补交换面后封存 {versions[-1]}，最早版本 {versions[0]} 字节不变")

    # 6) 在途下载最旧版本期间作废该版并回收：在途下载仍收完原卷
    target = versions[3]
    expected = payloads[target]
    result: dict[str, bytes] = {}

    def after_headers() -> None:
        status, payload, _ = post_form(
            args.base_url, "/versions/invalidate", {"version": target}
        )
        assert status == 200, payload[:300]
        status, payload, _ = post_form(args.base_url, "/archive/recycle", {})
        assert status == 200, payload[:300]

    result["body"] = inflight_download(
        args.base_url, target, after_headers, lambda: None
    )
    assert result["body"] == expected, "在途下载被回收截断或内容改变"
    print(f"✓ 在途下载 {target} 期间作废该版并回收，下载仍完整收完原卷")

    # 再作废最早的 3 版（累计 4 版，保留最近两版），回收并核对数据目录
    for version in versions[:3]:
        status, payload, _ = post_form(
            args.base_url, "/versions/invalidate", {"version": version}
        )
        assert status == 200, payload[:300]
    status, payload, _ = post_form(args.base_url, "/archive/recycle", {})
    assert status == 200, payload[:300]
    used = tree_bytes(args.archive_dir)
    assert used <= MAX_DATA_BYTES, f"数据目录 {used} 字节超过 96 MiB 预算"
    print(f"✓ 共封 6 版、作废 4 版并回收，数据目录 {used} 字节（≤ 96 MiB）")

    # 7) 回收后仍有效的版本下载不变；收卷/封存照常生效
    valid = versions[4:]
    for version in valid:
        status, payload, _ = get(
            args.base_url, f"/versions/download?version={version}"
        )
        assert status == 200 and payload == payloads[version], (
            f"回收后有效版 {version} 内容改变"
        )
    status, payload, _ = upload(
        args.base_url, os.path.join(rescan_dir, rescan["batches"][0]["file"]),
        rescan["batches"][0]["side"], rescan["batches"][0]["paper_numbers"],
    )
    assert status == 200, payload[:300]
    sources.add(
        rescan["batches"][0]["side"], os.path.join(rescan_dir, rescan["batches"][0]["file"]),
        rescan["batches"][0]["paper_numbers"],
    )
    new_version = seal(args.base_url)
    verify_version(args.base_url, new_version, sources)
    for version in valid:
        status, payload, _ = get(
            args.base_url, f"/versions/download?version={version}"
        )
        assert status == 200 and payload == payloads[version], (
            f"回收后有效版 {version} 内容改变"
        )
    print("✓ 回收后收卷/封存照常生效，有效版下载字节与封存时一致")

    print("\n全部收卷端到端校验通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
