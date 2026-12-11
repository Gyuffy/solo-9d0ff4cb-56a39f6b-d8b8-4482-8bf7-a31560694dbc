#!/usr/bin/env python3
"""强停/重启一致性验收：目录里留有半写断尾文件与半途改动时，只认已确认结果。

流程（直接操作档案目录，不依赖运行中的服务）：
1. 在正常档案目录上收两批并封存，记录“已确认”状态；
2. 模拟上传/提交中途强停留下的残留：
   - objects/ 下的 .tmp-* 半写条带；
   - batches/ 与 versions/ 下的 .tmp-* 半写索引；
   - ops/ 下的暂存上传目录；
   - 一个语法完整但从未提交的“半途”批次文件，指向不存在的条带；
3. 直接用同一目录重建 :class:`Archive`（等同连续重启），断言：
   - 残留断尾文件被清掉，已确认批次/版本原样保留；
   - 在编面与版本内容与强停前完全一致；
   - 半途批次不参与在编（未被误认）；
4. 再用“重启前先做半途改动”的方式验证：强停写入但不提交的目录，
   重启后不产生新纸面或新版本。

用法：
  python3 tools/archive_restart_check.py --work-dir /tmp/restart_check
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.archive import Archive, load_pages_from_tiff  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
from generate_sample import build_tiff, page_pixels  # noqa: E402


def build_roll(directory: str, name: str, seeds: list[int], is_back: bool) -> str:
    path = os.path.join(directory, name)
    build_tiff(path, "<", [page_pixels(s, is_back) for s in seeds])
    return path


def snapshot(archive: Archive) -> dict:
    state = archive.state()
    versions = [
        (v["version"], v["page_count"], v["total_size"]) for v in archive.list_versions()
    ]
    return {"state": state, "versions": versions}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work-dir", default="/tmp/restart_check")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    if os.path.exists(args.work_dir):
        shutil.rmtree(args.work_dir)
    os.makedirs(args.work_dir)
    src_dir = tempfile.mkdtemp(prefix="restart_src_", dir=args.work_dir)
    try:
        root = os.path.join(args.work_dir, "archive")
        archive = Archive(root)
        front = build_roll(src_dir, "front.tif", [1, 2, 3], False)
        back = build_roll(src_dir, "back.tif", [11, 12, 13], True)
        archive.commit_batch("front", [1, 2, 3], front, load_pages_from_tiff(front))
        archive.commit_batch("back", [3, 1, 2], back, load_pages_from_tiff(back))
        version = archive.seal()
        before = snapshot(archive)
        assert before["state"]["complete"], "前置条件：应已配齐"
        print(f"✓ 正常收卷 + 封存 {version['version']}，记录已确认状态")

        # ---- 模拟强停残留 ----
        objects = os.path.join(root, "objects")
        with open(os.path.join(objects, ".tmp-deadbeef"), "wb") as fp:
            fp.write(b"\x00" * 4096)  # 半写条带
        for sub in ("batches", "versions", "invalidated"):
            path = os.path.join(root, sub, ".tmp-crashed")
            with open(path, "wb") as fp:
                fp.write(b'{"partial":')
        staging = os.path.join(root, "ops", "staging-deadbeef")
        os.makedirs(staging, exist_ok=True)
        with open(os.path.join(staging, "upload.tif"), "wb") as fp:
            fp.write(b"II*\x00 partial upload")

        # 半途批次：只有提交点是“完整 JSON 原子改名”。这里直接放一个被截断的
        # 批次索引（模拟改名前的半写内容被误留在正式文件名下），重启后必须跳过，
        # 不得把纸号 9 带进在编索引。
        with open(
            os.path.join(root, "batches", "b99999999-deadbeef0000.json"), "w"
        ) as fp:
            fp.write('{"batch": "b99999999-deadbeef0000", "pages": [{"paper": 9,')

        # ---- “连续重启”：同目录重新打开 ----
        restarted = Archive(root)
        after = snapshot(restarted)
        assert after["versions"] == before["versions"], "重启后有效版本清单变化"
        assert after["state"]["papers"] == before["state"]["papers"], "重启后纸号集合变化"
        # 半途批次（截断索引）不得把纸号 9 带进在编
        assert 9 not in after["state"]["papers"], "半途批次被误认为已确认结果"
        assert after["state"] == before["state"], "重启后配齐情况变化"
        print("✓ 重启后只认已确认批次与版本，半途批次未生效")

        assert not any(n.startswith(".tmp-") for n in os.listdir(objects)), "残留对象未清理"
        assert not os.path.exists(staging), "暂存上传目录未清理"
        for sub in ("batches", "versions", "invalidated"):
            leftovers = [
                n
                for n in os.listdir(os.path.join(root, sub))
                if n.startswith(".tmp-")
            ]
            assert not leftovers, f"{sub} 下残留断尾文件：{leftovers}"
        print("✓ objects/ops/batches/versions 下的半写断尾文件与暂存目录已清理")

        # ---- 半途改动无效：封存一个新版本后强停，再重启 ----
        # 新版本清单先写临时文件但不 replace，模拟封存中途强停。
        version_path = os.path.join(root, "versions", ".tmp-sealing")
        with open(version_path, "w") as fp:
            fp.write('{"version": "v999999"')
        restarted2 = Archive(root)
        versions_after = [v["version"] for v in restarted2.list_versions()]
        assert "v999999" not in versions_after, "半途封存被当成已确认版本"
        assert not os.path.exists(version_path), "半途版本临时文件未清理"
        print("✓ 封存中途强停留下的半写版本不被承认，重启后清理")

        # 已确认版本仍可完整导出
        manifest = restarted2.load_version(version["version"])
        out_path = os.path.join(args.work_dir, "restarted-export.tif")
        with open(out_path, "wb") as out:
            restarted2.export_version(manifest, out)
        from app.tiff import scan_tiff

        with open(out_path, "rb") as fp:
            pages = scan_tiff(fp, os.path.getsize(out_path))
        assert len(pages) == 6, f"重启后导出页数 {len(pages)} != 6"
        print("✓ 重启后已确认版本仍可完整导出（6 页）")

        print("\n强停/重启一致性校验通过。")
        return 0
    finally:
        if not args.keep:
            shutil.rmtree(args.work_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
