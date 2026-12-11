#!/usr/bin/env python3
"""生成测试样例 TIFF（自包含，不依赖应用包）。

默认在输出目录生成
  front.tif   正面卷，64 页，每页 1024x1024 8 位灰度，未压缩，小端(II)
  back.tif    背面卷，64 页，同尺寸，未压缩，大端(MM)，纸序为固定洗牌
  manifest.json  两卷逐页纸号与期望合卷顺序

两卷像素负载各 64 MiB，合计正好 128 MiB（IFD/头部开销另计，约 2 KiB）。
同纸号的正/背页像素内容不同（背面页带“背面”特征），便于验证没有配错纸。
"""

from __future__ import annotations

import argparse
import json
import os
import random

PAGE_W = 1024
PAGE_H = 1024
ROW_BYTES = PAGE_W  # 8 位、单采样、无填充


def page_pixels(seed: int, is_back: bool) -> bytes:
    """生成确定性的逐页像素：每行 256 值块重复 4 次，背面行首置反。"""
    rng = random.Random(seed)
    base = bytes(rng.randrange(256) for _ in range(256))
    row = base * 4
    if is_back:
        row = bytes((255 - b) if col < 32 else b for col, b in enumerate(row))
    return row * PAGE_H


def packbits_encode(data: bytes) -> bytes:
    """标准 PackBits 编码（compression=32773）。"""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        run = 1
        while i + run < n and data[i + run] == data[i] and run < 128:
            run += 1
        if run >= 3:
            out.append((-(run - 1)) & 0xFF)
            out.append(data[i])
            i += run
            continue
        literal_start = i
        i += 1
        while i < n and i - literal_start < 128:
            if i + 2 < n and data[i] == data[i + 1] == data[i + 2]:
                break  # 后面出现可打包的重复串，字面值到此为止
            i += 1
        literal = data[literal_start:i]
        out.append(len(literal) - 1)
        out.extend(literal)
    return bytes(out)


def build_tiff(
    path: str,
    endian: str,
    page_bytes_list: list[bytes],
    compressions: list[int] | None = None,
) -> None:
    """按经典 TIFF 写出多页文件，每页一条带，IFD 放在文件尾部。"""
    little = endian == "<"
    order = "little" if little else "big"
    count = len(page_bytes_list)
    compressions = compressions or [1] * count
    assert len(compressions) == count

    with open(path, "wb") as fp:
        fp.write((b"II" if little else b"MM") + (42).to_bytes(2, order))
        fp.write((0).to_bytes(4, order))  # 首个 IFD 偏移占位
        strip_infos: list[tuple[int, int]] = []
        for pixels, compression in zip(page_bytes_list, compressions):
            payload = packbits_encode(pixels) if compression == 32773 else pixels
            offset = fp.tell()
            fp.write(payload)
            if len(payload) % 2:
                fp.write(b"\x00")
            strip_infos.append((offset, len(payload)))

        ifd_offsets: list[int] = []
        # IFD 连续排在所有条带之后，位置可提前算定
        ifd_region_start = fp.tell()
        for i in range(count):
            ifd_offsets.append(ifd_region_start + i * (2 + 8 * 12 + 4))

        def pack_entry(tag: int, ftype: int, value: int) -> bytes:
            entry = tag.to_bytes(2, order) + ftype.to_bytes(2, order) + (1).to_bytes(4, order)
            if ftype == 3:
                entry += value.to_bytes(2, order) + b"\x00\x00"
            else:
                entry += value.to_bytes(4, order)
            return entry

        for i, (pixels, compression) in enumerate(
            zip(page_bytes_list, compressions)
        ):
            offset, byte_count = strip_infos[i]
            entries = [
                (256, 4, PAGE_W),
                (257, 4, PAGE_H),
                (258, 3, 8),
                (259, 3, compression),
                (262, 3, 1),
                (273, 4, offset),
                (277, 3, 1),
                (278, 4 if byte_count > 0xFFFF else 3, byte_count),
            ]
            fp.write(len(entries).to_bytes(2, order))
            for tag, ftype, value in sorted(entries):
                fp.write(pack_entry(tag, ftype, value))
            next_ifd = ifd_offsets[i + 1] if i + 1 < count else 0
            fp.write(next_ifd.to_bytes(4, order))

        fp.seek(4)
        fp.write(ifd_offsets[0].to_bytes(4, order))


def fixed_shuffle(n: int) -> list[int]:
    rng = random.Random(20261209)
    order = list(range(n))
    rng.shuffle(order)
    return order  # order[i] = 第 i 个背面页对应的 0 基纸序号


def generate_main(out_dir: str, pages_per_roll: int, packbits: bool) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    front_pixels = [page_pixels(1000 + i, is_back=False) for i in range(pages_per_roll)]
    back_pixels = [page_pixels(2000 + i, is_back=True) for i in range(pages_per_roll)]
    # 正面卷纸序就是 1..N；背面卷按固定洗牌排列
    front_numbers = [i + 1 for i in range(pages_per_roll)]
    shuffle = fixed_shuffle(pages_per_roll)
    back_numbers = [idx + 1 for idx in shuffle]
    back_pixels = [back_pixels[idx] for idx in shuffle]

    front_path = os.path.join(out_dir, "front.tif")
    back_path = os.path.join(out_dir, "back.tif")
    if packbits:
        build_tiff(front_path, "<", front_pixels, [32773] * pages_per_roll)
        build_tiff(back_path, ">", back_pixels, [32773] * pages_per_roll)
    else:
        build_tiff(front_path, "<", front_pixels)
        build_tiff(back_path, ">", back_pixels)

    expected_order: list[dict[str, int]] = []
    for paper in front_numbers:
        expected_order.append({"paper": paper, "side": "front"})
        expected_order.append({"paper": paper, "side": "back"})
    manifest = {
        "front": {
            "file": "front.tif",
            "endian": "II",
            "compression": 32773 if packbits else 1,
            "pages": pages_per_roll,
            "paper_numbers": front_numbers,
        },
        "back": {
            "file": "back.tif",
            "endian": "MM",
            "compression": 32773 if packbits else 1,
            "pages": pages_per_roll,
            "paper_numbers": back_numbers,
        },
        "expected_merged_order": expected_order,
        "strip_payload_bytes": pages_per_roll * ROW_BYTES * PAGE_H * 2,
    }
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as fp:
        json.dump(manifest, fp, ensure_ascii=False, indent=2)
    return manifest


# ---- 坏档生成：每类一个目录，供端到端测试断言“不出成品” ----

def generate_bad_cases(out_dir: str) -> None:
    pixels = [page_pixels(9000 + i, False) for i in range(3)]
    d = os.path.join(out_dir, "bad_ifd_cycle")
    os.makedirs(d, exist_ok=True)
    good = os.path.join(d, "front.tif")
    build_tiff(good, "<", pixels)
    cyclic = os.path.join(d, "back.tif")
    build_tiff(cyclic, ">", pixels)
    with open(cyclic, "r+b") as fp:  # 把“下一 IFD 偏移”改成第一个 IFD，制造环
        fp.seek(4)
        first_ifd = int.from_bytes(fp.read(4), "big")
        fp.seek(first_ifd + 2 + 12 * 8)
        fp.write(first_ifd.to_bytes(4, "big"))

    d = os.path.join(out_dir, "bad_strip_oob")
    os.makedirs(d, exist_ok=True)
    build_tiff(os.path.join(d, "front.tif"), "<", pixels)
    oob = os.path.join(d, "back.tif")
    build_tiff(oob, ">", pixels)
    with open(oob, "r+b") as fp:  # 条带偏移改成接近文件尾的越界值
        fp.seek(4)
        first_ifd = int.from_bytes(fp.read(4), "big")
        fp.seek(first_ifd + 2 + 5 * 12 + 8)  # 第 6 个标签(StripOffsets)的值区
        fp.write((0xFFFFFFF0).to_bytes(4, "big"))

    # 重号 / 缺面 / 数量不符不需要坏 TIFF，用正常小档 + 错误纸号触发
    d = os.path.join(out_dir, "tiny_good")
    os.makedirs(d, exist_ok=True)
    build_tiff(os.path.join(d, "front.tif"), "<", pixels)
    build_tiff(os.path.join(d, "back.tif"), ">", pixels)
    with open(os.path.join(d, "paper_numbers.json"), "w", encoding="utf-8") as fp:
        json.dump(
            {
                "good_front": [1, 2, 3],
                "good_back": [3, 1, 2],
                "dup_front": [1, 1, 3],
                "missing_back": [3, 1, 1],  # 含重号；另备纯缺面
                "missing_only_back": [3, 1, 4],
                "count_mismatch_front": [1, 2],
            },
            fp,
            ensure_ascii=False,
            indent=2,
        )


def generate_archive_cases(out_dir: str) -> None:
    """生成持久收卷验收样例。

    布局：
      volume/front.tif    32 张纸正面，每页 1024x1024 8 位灰度未压缩（32 MiB）
      volume/back.tif     32 张纸背面，同尺寸（32 MiB），纸序固定洗牌
      volume/manifest.json  两卷逐页纸号与期望成品顺序
      rescan/batch-XX.tif   8 个单面补扫批，每批 8 页、每页 1 MiB（单批 8 MiB）
      rescan/manifest.json  各批面别、纸号与所替换/新增的纸面
      broken/               断尾坏样（截断、头损坏、条带越界、IFD 成环）
    合计样卷 64 MiB；单面重扫批 8 个 × 8 MiB = 64 MiB，共 64 次 1 MiB 页上传。
    """
    vol_dir = os.path.join(out_dir, "volume")
    os.makedirs(vol_dir, exist_ok=True)
    manifest = generate_main(vol_dir, 32, packbits=False)

    small_w = small_h = 1024  # 1 MiB/页（8 位灰度）
    rescan_dir = os.path.join(out_dir, "rescan")
    os.makedirs(rescan_dir, exist_ok=True)
    # 8 个单面批，合计 64 页；不同批覆盖不同纸号，其中部分纸面被多次重扫，
    # 用于验证“同号同面重传只换该面”。
    batches = []
    paper_plan = [
        ("back", list(range(1, 9))),
        ("back", list(range(9, 17))),
        ("front", list(range(17, 25))),
        ("back", list(range(25, 33))),
        ("front", [2, 4, 6, 8, 10, 12, 14, 16]),
        ("back", [3, 5, 7, 9, 11, 13, 15, 17]),
        ("front", [1, 3, 5, 7, 9, 11, 13, 15]),
        ("back", [2, 4, 6, 8, 10, 12, 14, 16]),
    ]
    for i, (side, papers) in enumerate(paper_plan, start=1):
        path = os.path.join(rescan_dir, f"batch-{i:02d}.tif")
        pixels = [
            page_pixels(5000 + p + (100 if side == "back" else 0), is_back=(side == "back"))
            for p in papers
        ]
        # 重扫批按 1024x1024 单页写：精确 1 MiB/页，共 8 MiB/批；
        # 每批大端，模拟不同扫描仪产出的重扫卷（与样卷小端/大端混用）。
        build_tiff(path, ">" if i % 2 == 0 else "<", pixels)
        batches.append(
            {
                "file": os.path.basename(path),
                "side": side,
                "paper_numbers": papers,
                "page_bytes": small_w * small_h,
                "bytes": os.path.getsize(path),
            }
        )
    with open(os.path.join(rescan_dir, "manifest.json"), "w", encoding="utf-8") as fp:
        json.dump(
            {
                "page_size": [small_w, small_h],
                "page_bytes": small_w * small_h,
                "batch_count": len(batches),
                "total_pages": sum(len(b["paper_numbers"]) for b in batches),
                "total_bytes": sum(b["bytes"] for b in batches),
                "batches": batches,
            },
            fp,
            ensure_ascii=False,
            indent=2,
        )

    # 定版后的补交换面批：只换背面 1..8，内容与前面所有批次不同，
    # 用于验证“后续补交换面不改旧版”。
    swap_dir = os.path.join(out_dir, "swap")
    os.makedirs(swap_dir, exist_ok=True)
    swap_numbers = list(range(1, 9))
    build_tiff(
        os.path.join(swap_dir, "swap-back.tif"),
        ">",
        [page_pixels(8000 + p, is_back=True) for p in swap_numbers],
    )
    with open(os.path.join(swap_dir, "manifest.json"), "w", encoding="utf-8") as fp:
        json.dump(
            {"side": "back", "file": "swap-back.tif", "paper_numbers": swap_numbers},
            fp,
            ensure_ascii=False,
            indent=2,
        )

    broken_dir = os.path.join(out_dir, "broken")
    os.makedirs(broken_dir, exist_ok=True)
    good_pixels = [page_pixels(7000 + i, False) for i in range(2)]
    good = os.path.join(broken_dir, "good.tif")
    build_tiff(good, "<", good_pixels)

    truncated = os.path.join(broken_dir, "truncated.tif")
    with open(good, "rb") as src, open(truncated, "wb") as dst:
        dst.write(src.read(os.path.getsize(good) // 2))

    bad_magic = os.path.join(broken_dir, "bad_magic.tif")
    with open(bad_magic, "wb") as fp:
        # 字节序标记合法，但魔数是 43 而不是 42（BigTIFF/非经典 TIFF）
        fp.write(b"II\x2b\x00\x08\x00\x00\x00" + b"\x00" * 64)

    oob = os.path.join(broken_dir, "strip_oob.tif")
    build_tiff(oob, ">", good_pixels)
    with open(oob, "r+b") as fp:
        fp.seek(4)
        first_ifd = int.from_bytes(fp.read(4), "big")
        fp.seek(first_ifd + 2 + 5 * 12 + 8)
        fp.write((0xFFFFFFF0).to_bytes(4, "big"))

    cycle = os.path.join(broken_dir, "ifd_cycle.tif")
    build_tiff(cycle, ">", good_pixels)
    with open(cycle, "r+b") as fp:
        fp.seek(4)
        first_ifd = int.from_bytes(fp.read(4), "big")
        # 第一个 IFD 的“下一 IFD 偏移”紧跟在 8 个条目之后
        fp.seek(first_ifd + 2 + 8 * 12)
        fp.write(first_ifd.to_bytes(4, "big"))

    with open(os.path.join(broken_dir, "manifest.json"), "w", encoding="utf-8") as fp:
        json.dump(
            {
                "good": "good.tif",
                "cases": {
                    "truncated": {"file": "truncated.tif", "expect": "截断"},
                    "bad_magic": {"file": "bad_magic.tif", "expect": "魔数"},
                    "strip_oob": {"file": "strip_oob.tif", "expect": "条带越界"},
                    "ifd_cycle": {"file": "ifd_cycle.tif", "expect": "成环"},
                },
            },
            fp,
            ensure_ascii=False,
            indent=2,
        )
    print(
        f"已生成收卷样例于 {out_dir}/：样卷 {manifest['strip_payload_bytes']} 字节，"
        f"{len(batches)} 个单面重扫批共 {sum(len(b['paper_numbers']) for b in batches)} 页"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="生成合卷样例 TIFF")
    ap.add_argument("--out", default="samples", help="输出目录")
    ap.add_argument(
        "--mode",
        choices=("full", "tiny", "bad", "packbits", "archive"),
        default="full",
        help=(
            "full=128MiB 异序样例；tiny=3 页小样；packbits=3 页 PackBits 样例；"
            "bad=坏档集合；archive=32 纸 64MiB 样卷 + 8 个重扫批 + 断尾坏样"
        ),
    )
    args = ap.parse_args()
    if args.mode == "full":
        manifest = generate_main(args.out, 64, packbits=False)
        print(
            f"已生成 128 MiB 异序样例于 {args.out}/：",
            f"条带负载 {manifest['strip_payload_bytes']} 字节",
        )
    elif args.mode == "tiny":
        manifest = generate_main(args.out, 3, packbits=False)
        print(f"已生成 3 页小样于 {args.out}/")
    elif args.mode == "packbits":
        manifest = generate_main(args.out, 3, packbits=True)
        print(f"已生成 PackBits 小样于 {args.out}/")
    elif args.mode == "archive":
        generate_archive_cases(args.out)
    else:
        generate_bad_cases(args.out)
        print(f"已生成坏档集合于 {args.out}/")


if __name__ == "__main__":
    main()
