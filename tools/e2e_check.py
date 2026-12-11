#!/usr/bin/env python3
"""端到端校验：通过 HTTP 上传到运行中的服务，验证成品与错误处理。

不依赖第三方库；TIFF 结构复用应用自带的 app.tiff 扫描器，
条带字节一致性用手工比对完成。

用法：
  python3 tools/e2e_check.py --base-url http://127.0.0.1:8000 \
      --front samples/front.tif --back samples/back.tif \
      --front-numbers 1..N --back-numbers <manifest 中的序列>
纸号可直接传 manifest.json：--manifest samples/manifest.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.tiff import scan_tiff  # noqa: E402


def _multipart_body(fields: dict[str, str], files: dict[str, str]) -> tuple[bytes, str]:
    boundary = "----tiffmerge-e2e-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")
    for name, path in files.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"; '
            f'filename="{os.path.basename(path)}"\r\n'.encode()
        )
        chunks.append(b"Content-Type: image/tiff\r\n\r\n")
        with open(path, "rb") as fp:
            chunks.append(fp.read())
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), boundary


def post_merge(base_url: str, fields: dict[str, str], files: dict[str, str]):
    body, boundary = _multipart_body(fields, files)
    req = urllib.request.Request(
        base_url.rstrip("/") + "/merge",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def expect_failure(label: str, status: int, payload: bytes, expected_text: str) -> None:
    assert status >= 400, f"{label}：应失败却返回 {status}"
    text = payload.decode("utf-8", errors="replace")
    assert expected_text in text, f"{label}：错误页未包含“{expected_text}”，实际：{text[:200]}"
    print(f"  ✓ {label}：HTTP {status}，原因提示正确")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--front", required=True)
    ap.add_argument("--back", required=True)
    ap.add_argument("--manifest")
    ap.add_argument("--bad-dir", help="坏档目录（tools/generate_sample.py --mode bad 的输出）")
    args = ap.parse_args()

    if args.manifest:
        with open(args.manifest, encoding="utf-8") as fp:
            manifest = json.load(fp)
        front_numbers = manifest["front"]["paper_numbers"]
        back_numbers = manifest["back"]["paper_numbers"]
    else:
        ap.error("当前脚本要求 --manifest")

    fields_ok = {
        "front_numbers": " ".join(map(str, front_numbers)),
        "back_numbers": " ".join(map(str, back_numbers)),
    }
    files = {"front_file": args.front, "back_file": args.back}

    print("1) 正常合卷请求")
    status, payload, headers = post_merge(args.base_url, fields_ok, files)
    assert status == 200, f"合卷失败：HTTP {status} {payload[:300]!r}"
    assert headers.get("Content-Type", "").startswith("image/tiff")
    with tempfile.NamedTemporaryFile(suffix=".tif", delete=False) as tmp:
        tmp.write(payload)
        merged_path = tmp.name
    print(f"  ✓ HTTP 200，成品 {len(payload)} 字节，保存至 {merged_path}")

    print("2) 成品结构与页序校验")
    with open(merged_path, "rb") as mfp, open(args.front, "rb") as ffp, open(
        args.back, "rb"
    ) as bfp:
        merged = scan_tiff(mfp, os.path.getsize(merged_path))
        fpages = scan_tiff(ffp, os.path.getsize(args.front))
        bpages = scan_tiff(bfp, os.path.getsize(args.back))
        expected_count = (len(fpages) + len(bpages))
        assert len(merged) == expected_count, f"成品页数 {len(merged)} != {expected_count}"

        back_by_number = {
            num: page for num, page in zip(back_numbers, bpages)
        }
        expected_sequence: list[tuple[str, int]] = []
        for num in front_numbers:
            expected_sequence.append(("f", num))
            expected_sequence.append(("b", num))

        for i, (side, number) in enumerate(expected_sequence):
            mp = merged[i]
            mfp.seek(mp.strip_offset)
            strip = mfp.read(mp.strip_byte_count)
            if side == "f":
                src_index = front_numbers.index(number)
                src = fpages[src_index]
                ffp.seek(src.strip_offset)
                src_strip = ffp.read(src.strip_byte_count)
                source_fp = ffp
            else:
                src = back_by_number[number]
                bfp.seek(src.strip_offset)
                src_strip = bfp.read(src.strip_byte_count)
                source_fp = bfp
            assert strip == src_strip, (
                f"成品第 {i + 1} 页（纸号 {number} {side}）条带字节与源页不一致"
            )
            assert mp.compression == src.compression
            assert (mp.width, mp.length) == (src.width, src.length)
            # 再直接从源文件原偏移读一遍，彻底排除文件指针复用干扰
            source_fp.seek(src.strip_offset)
            assert source_fp.read(src.strip_byte_count) == strip
        print(f"  ✓ {len(merged)} 页页序为正面卷纸序、每纸先正后背")
        print("  ✓ 每页条带原始字节、压缩方式、尺寸与源页逐字节一致")

    print("3) 错误输入必须被拒绝且不出 TIFF")
    # 重号
    dup_fields = dict(fields_ok)
    dup_fields["front_numbers"] = " ".join(
        str(n if i != 1 else front_numbers[0]) for i, n in enumerate(front_numbers)
    )
    status, payload, _ = post_merge(args.base_url, dup_fields, files)
    expect_failure("正面卷重号", status, payload, "重号")

    # 纸号数量不符
    mismatch_fields = dict(fields_ok)
    mismatch_fields["back_numbers"] = " ".join(map(str, back_numbers[:-1]))
    status, payload, _ = post_merge(args.base_url, mismatch_fields, files)
    expect_failure("背面卷纸号数量不符", status, payload, "不一致")

    # 缺面
    missing_fields = dict(fields_ok)
    flipped = list(back_numbers)
    flipped[0] = flipped[1]  # 制造重号同时破坏集合；另造纯集合差异
    missing_fields["back_numbers"] = " ".join(
        str(n if n != back_numbers[0] else max(back_numbers) + 1) for n in back_numbers
    )
    status, payload, _ = post_merge(args.base_url, missing_fields, files)
    expect_failure("缺面/多余面", status, payload, "缺面")

    # 非 TIFF 上传
    with tempfile.NamedTemporaryFile(suffix=".tif", delete=False) as junk:
        junk.write(b"this is definitely not a tiff" * 10)
        junk_path = junk.name
    status, payload, _ = post_merge(
        args.base_url, fields_ok, {"front_file": junk_path, "back_file": args.back}
    )
    expect_failure("非 TIFF 文件", status, payload, "经典 TIFF")

    if args.bad_dir:
        print("4) 结构性坏档必须被拒绝")
        cycle = os.path.join(args.bad_dir, "bad_ifd_cycle")
        status, payload, _ = post_merge(
            args.base_url,
            fields_ok,
            {
                "front_file": os.path.join(cycle, "front.tif"),
                "back_file": os.path.join(cycle, "back.tif"),
            },
        )
        expect_failure("IFD 成环", status, payload, "成环")

        oob = os.path.join(args.bad_dir, "bad_strip_oob")
        status, payload, _ = post_merge(
            args.base_url,
            fields_ok,
            {
                "front_file": os.path.join(oob, "front.tif"),
                "back_file": os.path.join(oob, "back.tif"),
            },
        )
        expect_failure("条带越界", status, payload, "条带越界")

    print("\n全部端到端校验通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
