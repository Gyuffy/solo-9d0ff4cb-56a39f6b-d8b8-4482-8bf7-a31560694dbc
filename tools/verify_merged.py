#!/usr/bin/env python3
"""对成品 TIFF 做流式逐页比对（不把任何整文件载入内存）。

校验：
1. 成品页数 = 两卷页数之和，顺序为正面卷纸序，每纸先正后背；
2. 成品每页条带原始字节与对应源页条带逐字节相等（64 KiB 分块比对）；
3. 每页压缩方式、宽高、8 位灰度单通道属性与源页一致。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.tiff import scan_tiff  # noqa: E402

CHUNK = 64 * 1024


def strip_digest(fp, page) -> tuple[str, int]:
    fp.seek(page.strip_offset)
    h = hashlib.sha256()
    remaining = page.strip_byte_count
    while remaining:
        chunk = fp.read(min(CHUNK, remaining))
        if not chunk:
            raise EOFError("条带读取提前结束")
        h.update(chunk)
        remaining -= len(chunk)
    return h.hexdigest(), page.strip_byte_count


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--merged", required=True)
    ap.add_argument("--front", required=True)
    ap.add_argument("--back", required=True)
    ap.add_argument("--manifest", required=True)
    args = ap.parse_args()

    manifest = json.load(open(args.manifest, encoding="utf-8"))
    front_numbers = manifest["front"]["paper_numbers"]
    back_numbers = manifest["back"]["paper_numbers"]

    with open(args.merged, "rb") as mfp, open(args.front, "rb") as ffp, open(
        args.back, "rb"
    ) as bfp:
        merged = scan_tiff(mfp, os.path.getsize(args.merged))
        fpages = scan_tiff(ffp, os.path.getsize(args.front))
        bpages = scan_tiff(bfp, os.path.getsize(args.back))

        assert len(merged) == len(fpages) + len(bpages)
        back_by_number = dict(zip(back_numbers, bpages))

        expected = []
        for number in front_numbers:
            expected.append(("f", number, fpages[front_numbers.index(number)]))
            expected.append(("b", number, back_by_number[number]))

        for i, (side, number, src) in enumerate(expected):
            mp = merged[i]
            m_digest, m_len = strip_digest(mfp, mp)
            s_digest, s_len = strip_digest(ffp if side == "f" else bfp, src)
            assert m_len == s_len, f"第 {i+1} 页条带长度不符"
            assert m_digest == s_digest, f"第 {i+1} 页（纸号 {number} {side}）条带字节不符"
            assert mp.compression == src.compression
            assert (mp.width, mp.length, mp.bits_per_sample, mp.samples_per_pixel) == (
                src.width,
                src.length,
                src.bits_per_sample,
                src.samples_per_pixel,
            )
        # 顺序断言：偶数页来自正面卷且严格按正面纸序，奇数页为同纸号背面
        for j, number in enumerate(front_numbers):
            assert merged[2 * j].compression == fpages[j].compression
            assert merged[2 * j + 1].compression == back_by_number[number].compression

    print(f"成品 {len(merged)} 页全部校验通过：")
    print(" - 页序 = 正面卷纸序，每张纸先正面后背面")
    print(" - 各页条带原始字节（SHA-256 分块比对）与源页逐字节一致")
    print(" - 压缩方式（未压缩/PackBits）、宽高、8 位灰度属性逐页一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
