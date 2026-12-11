"""TIFF 解析 / 合卷逻辑的单元测试（标准库 unittest）。"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.merger import MergeError, build_plan, parse_paper_numbers, write_merged
from app.tiff import TIFFError, scan_tiff

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
from generate_sample import build_tiff, packbits_encode, page_pixels  # noqa: E402


def packbits_decode(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(data):
        n = data[i]
        i += 1
        if n <= 127:
            count = n + 1
            out.extend(data[i : i + count])
            i += count
        elif n >= 129:
            count = 257 - n
            out.extend(bytes([data[i]]) * count)
            i += 1
    return bytes(out)


class TiffScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()

    def _path(self, name: str) -> str:
        return os.path.join(self.tmp, name)

    def test_scan_both_endians_and_packbits(self) -> None:
        pixels = [page_pixels(1, False), page_pixels(2, True)]
        little_path = self._path("le.tif")
        big_path = self._path("be.tif")
        build_tiff(little_path, "<", pixels, [1, 32773])
        build_tiff(big_path, ">", pixels, [32773, 1])
        for path, endian in ((little_path, "<"), (big_path, ">")):
            with open(path, "rb") as fp:
                pages = scan_tiff(fp, os.path.getsize(path))
            self.assertEqual(len(pages), 2)
            self.assertTrue(all(p.endian == endian for p in pages))
            self.assertEqual([p.compression for p in pages], [1, 32773] if endian == "<" else [32773, 1])
            self.assertEqual(pages[0].width, 1024)
            self.assertEqual(pages[0].length, 1024)

    def test_packbits_payload_decodes_to_original_pixels(self) -> None:
        pixels = [page_pixels(7, True)]
        path = self._path("pb.tif")
        build_tiff(path, "<", pixels, [32773])
        with open(path, "rb") as fp:
            pages = scan_tiff(fp, os.path.getsize(path))
            fp.seek(pages[0].strip_offset)
            payload = fp.read(pages[0].strip_byte_count)
        self.assertEqual(packbits_decode(payload), pixels[0])
        self.assertEqual(packbits_encode(pixels[0]), payload)  # 确定性编码

    def test_ifd_cycle_rejected(self) -> None:
        path = self._path("cycle.tif")
        build_tiff(path, ">", [page_pixels(1, False), page_pixels(2, False)])
        with open(path, "r+b") as fp:
            fp.seek(4)
            first_ifd = int.from_bytes(fp.read(4), "big")
            fp.seek(first_ifd + 2 + 8 * 12)
            fp.write(first_ifd.to_bytes(4, "big"))
        with open(path, "rb") as fp, self.assertRaisesRegex(TIFFError, "成环"):
            scan_tiff(fp, os.path.getsize(path))

    def test_strip_out_of_bounds_rejected(self) -> None:
        path = self._path("oob.tif")
        build_tiff(path, "<", [page_pixels(1, False)])
        with open(path, "r+b") as fp:
            fp.seek(4)
            first_ifd = struct.unpack("<I", fp.read(4))[0]
            fp.seek(first_ifd + 2 + 5 * 12 + 8)
            fp.write(struct.pack("<I", 0xFFFFFFF0))
        with open(path, "rb") as fp, self.assertRaisesRegex(TIFFError, "条带越界"):
            scan_tiff(fp, os.path.getsize(path))

    def test_wrong_uncompressed_byte_count_rejected(self) -> None:
        path = self._path("wrongcount.tif")
        build_tiff(path, "<", [page_pixels(1, False)])
        with open(path, "r+b") as fp:
            fp.seek(4)
            first_ifd = struct.unpack("<I", fp.read(4))[0]
            # 第 8 个标签 StripByteCounts 的 LONG 值
            fp.seek(first_ifd + 2 + 7 * 12 + 8)
            fp.write(struct.pack("<I", 12345))
        with open(path, "rb") as fp, self.assertRaisesRegex(TIFFError, "宽×高"):
            scan_tiff(fp, os.path.getsize(path))

    def test_bad_magic_and_truncation_rejected(self) -> None:
        path = self._path("bad.tif")
        with open(path, "w") as fp:
            fp.write("not a tiff file at all, just text")
        with open(path, "rb") as fp, self.assertRaises(TIFFError):
            scan_tiff(fp, os.path.getsize(path))
        with open(path, "wb") as fp:
            fp.write(b"II\x2a\x00")  # 头被截断
        with open(path, "rb") as fp, self.assertRaises(TIFFError):
            scan_tiff(fp, os.path.getsize(path))

    def test_no_ifd_rejected(self) -> None:
        path = self._path("empty.tif")
        with open(path, "wb") as fp:
            fp.write(b"MM\x00\x2a\x00\x00\x00\x00")
        with open(path, "rb") as fp, self.assertRaisesRegex(TIFFError, "没有任何页面"):
            scan_tiff(fp, os.path.getsize(path))


class MergePlanTests(unittest.TestCase):
    def _pages(self, n: int):
        class P:  # 轻量替身，build_plan 只用到 index
            def __init__(self, i: int):
                self.index = i

        return [P(i) for i in range(n)]

    def test_duplicate_paper_number(self) -> None:
        pages = self._pages(3)
        with self.assertRaisesRegex(MergeError, "重号"):
            build_plan(pages, [1, 1, 2], pages, [1, 2, 3])
        with self.assertRaisesRegex(MergeError, "重号"):
            build_plan(pages, [1, 2, 3], pages, [3, 3, 1])

    def test_missing_side(self) -> None:
        pages = self._pages(3)
        with self.assertRaisesRegex(MergeError, "缺面"):
            build_plan(pages, [1, 2, 3], pages, [1, 2, 4])
        with self.assertRaisesRegex(MergeError, "缺面"):
            build_plan(pages, [1, 2, 3], pages, [2, 3, 4])

    def test_count_mismatch(self) -> None:
        pages3 = self._pages(3)
        pages2 = self._pages(2)
        pages4 = self._pages(4)
        with self.assertRaisesRegex(MergeError, "正面卷纸号 2 条与页数 3 不一致"):
            build_plan(pages3, [1, 2], pages3, [1, 2, 3])
        with self.assertRaisesRegex(MergeError, "正面卷纸号 3 条与页数 2 不一致"):
            build_plan(pages2, [1, 2, 3], pages3, [1, 2, 3])
        with self.assertRaisesRegex(MergeError, "背面卷纸号 4 条与页数 3 不一致"):
            build_plan(pages3, [1, 2, 3], pages3, [1, 2, 3, 4])
        # 两卷页数相同但纸号集合不一致 -> 缺面
        with self.assertRaisesRegex(MergeError, "缺面"):
            build_plan(pages3, [1, 2, 3], pages3, [1, 2, 4])
    def test_plan_uses_front_order(self) -> None:
        fp_pages = self._pages(3)
        bp_pages = self._pages(3)
        plan = build_plan(fp_pages, [3, 1, 2], bp_pages, [2, 3, 1])
        self.assertEqual([p[2] for p in plan], [3, 1, 2])
        # 背面页 3 在背面卷第 2 页(index=1)，纸号 1 在 index=2，纸号 2 在 index=0
        self.assertEqual([p[1].index for p in plan], [1, 2, 0])

    def test_parse_numbers(self) -> None:
        self.assertEqual(parse_paper_numbers(" 1\n2\t3  \n 4"), [1, 2, 3, 4])
        with self.assertRaises(MergeError):
            parse_paper_numbers("1 a 3")
        with self.assertRaises(MergeError):
            parse_paper_numbers("1 -2 3")


class MergeOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()

    def test_merged_pixels_and_strip_bytes_identical(self) -> None:
        front_pixels = [page_pixels(100 + i, False) for i in range(4)]
        back_pixels = [page_pixels(200 + i, True) for i in range(4)]
        front_path = os.path.join(self.tmp, "f.tif")
        back_path = os.path.join(self.tmp, "b.tif")
        build_tiff(front_path, "<", front_pixels, [1, 32773, 1, 32773])
        build_tiff(back_path, ">", back_pixels, [32773, 1, 32773, 1])
        out_path = os.path.join(self.tmp, "m.tif")

        with open(front_path, "rb") as ffp, open(back_path, "rb") as bfp:
            fpages = scan_tiff(ffp, os.path.getsize(front_path))
            bpages = scan_tiff(bfp, os.path.getsize(back_path))
            plan = build_plan(fpages, [4, 2, 1, 3], bpages, [3, 1, 4, 2])
            with open(out_path, "wb") as out:
                write_merged(plan, ffp, bfp, out)

        with open(out_path, "rb") as out, open(front_path, "rb") as ffp, open(
            back_path, "rb"
        ) as bfp:
            merged = scan_tiff(out, os.path.getsize(out_path))
            self.assertEqual(len(merged), 8)  # 每张纸正反两页
            self.assertTrue(all(p.endian == "<" for p in merged))
            # 成品逐页条带字节必须与源页条带原始字节逐字节相等
            src_pixels = {("f", i): front_pixels[i] for i in range(4)}
            src_pixels.update({("b", i): back_pixels[i] for i in range(4)})
            front_order = [4, 2, 1, 3]
            back_index = {3: 0, 1: 1, 4: 2, 2: 3}
            front_index = {4: 0, 2: 1, 1: 2, 3: 3}
            for out_i, mp in enumerate(merged):
                out.seek(mp.strip_offset)
                strip = out.read(mp.strip_byte_count)
                paper = front_order[out_i // 2]
                if out_i % 2 == 0:
                    src_page = fpages[front_index[paper]]
                    ffp.seek(src_page.strip_offset)
                    expected = ffp.read(src_page.strip_byte_count)
                    expected_pixels = src_pixels[("f", front_index[paper])]
                else:
                    src_page = bpages[back_index[paper]]
                    bfp.seek(src_page.strip_offset)
                    expected = bfp.read(src_page.strip_byte_count)
                    expected_pixels = src_pixels[("b", back_index[paper])]
                self.assertEqual(strip, expected)  # 条带原始字节一致
                self.assertEqual(mp.compression, src_page.compression)
                raw = strip if mp.compression == 1 else packbits_decode(strip)
                self.assertEqual(raw, expected_pixels)  # 像素一致

    def test_merged_ifd_chain_is_acyclic_and_offsets_valid(self) -> None:
        front_pixels = [page_pixels(1, False), page_pixels(2, False)]
        back_pixels = [page_pixels(3, True), page_pixels(4, True)]
        front_path = os.path.join(self.tmp, "f.tif")
        back_path = os.path.join(self.tmp, "b.tif")
        build_tiff(front_path, "<", front_pixels)
        build_tiff(back_path, ">", back_pixels)
        out_path = os.path.join(self.tmp, "m.tif")
        with open(front_path, "rb") as ffp, open(back_path, "rb") as bfp:
            fpages = scan_tiff(ffp, os.path.getsize(front_path))
            bpages = scan_tiff(bfp, os.path.getsize(back_path))
            plan = build_plan(fpages, [1, 2], bpages, [2, 1])
            with open(out_path, "wb") as out:
                write_merged(plan, ffp, bfp, out)
        with open(out_path, "rb") as out:
            pages = scan_tiff(out, os.path.getsize(out_path))  # 能过全部结构校验
        self.assertEqual(len(pages), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
