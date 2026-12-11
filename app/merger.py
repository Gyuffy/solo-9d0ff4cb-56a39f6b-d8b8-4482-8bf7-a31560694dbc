"""纸号核对与合卷写出。

合卷规则
--------
* 正面卷的纸序决定成品顺序；每张纸先正面页、后背面页。
* 两卷各自不允许重号；两卷纸号集合必须完全一致，否则报缺面/多余面。
* 纸号条数必须与各自卷的页数一致。

成品
----
输出经典 TIFF（统一小端 II），每页一个 IFD、一条带。条带字节从源文件
原样分块拷贝（不重编码、不解压），因此各页像素与条带原始字节与源页一致。
整个过程顺序流式处理，内存占用为常数级。
"""

from __future__ import annotations

from typing import BinaryIO

from .tiff import (
    PageInfo,
    TAG_BITS_PER_SAMPLE,
    TAG_COMPRESSION,
    TAG_IMAGE_LENGTH,
    TAG_IMAGE_WIDTH,
    TAG_PHOTOMETRIC,
    TAG_SAMPLES_PER_PIXEL,
    TAG_STRIP_BYTE_COUNTS,
    TAG_STRIP_OFFSETS,
)

# 流式拷贝的块大小：远小于 32 MiB 的内存增量预算
_COPY_CHUNK = 64 * 1024
# 经典 TIFF 偏移是 uint32，成品不得超过 4 GiB
_MAX_OUTPUT_SIZE = 0xFFFFFFFF
_IFD_BYTES = 2 + 8 * 12 + 4  # 条目数 + 8 个标签 + 下一 IFD 偏移


class MergeError(Exception):
    """纸号或合卷条件不满足，消息可直接展示给用户。"""


def parse_paper_numbers(text: str) -> list[int]:
    """解析逐页纸号文本：空白（换行/空格/制表）分隔，只接受正整数。"""
    numbers: list[int] = []
    for token in text.split():
        if not token.isascii() or not token.isdigit():
            raise MergeError(f"纸号“{token}”不是纯数字，逐页纸号必须为正整数")
        value = int(token)
        if value <= 0:
            raise MergeError("纸号必须为正整数")
        numbers.append(value)
    return numbers


def build_plan(
    front_pages: list[PageInfo],
    front_numbers: list[int],
    back_pages: list[PageInfo],
    back_numbers: list[int],
) -> list[tuple[PageInfo, PageInfo, int]]:
    """按正面卷纸序生成 (正面页, 背面页, 纸号) 的合卷计划。"""
    if len(front_numbers) != len(front_pages):
        raise MergeError(
            f"正面卷纸号 {len(front_numbers)} 条与页数 {len(front_pages)} 不一致"
        )
    if len(back_numbers) != len(back_pages):
        raise MergeError(
            f"背面卷纸号 {len(back_numbers)} 条与页数 {len(back_pages)} 不一致"
        )

    front_seen: dict[int, int] = {}
    for page, number in zip(front_pages, front_numbers):
        if number in front_seen:
            raise MergeError(
                f"正面卷纸号 {number} 重号（第 {front_seen[number] + 1} 页与"
                f"第 {page.index + 1} 页）"
            )
        front_seen[number] = page.index

    back_seen: dict[int, int] = {}
    back_by_number: dict[int, PageInfo] = {}
    for page, number in zip(back_pages, back_numbers):
        if number in back_seen:
            raise MergeError(
                f"背面卷纸号 {number} 重号（第 {back_seen[number] + 1} 页与"
                f"第 {page.index + 1} 页）"
            )
        back_seen[number] = page.index
        back_by_number[number] = page

    missing = sorted(set(front_numbers) - set(back_numbers))
    if missing:
        raise MergeError(
            "缺面：以下纸号只有正面没有背面：" + ", ".join(map(str, missing))
        )
    extra = sorted(set(back_numbers) - set(front_numbers))
    if extra:
        raise MergeError(
            "缺面：以下纸号只有背面没有正面：" + ", ".join(map(str, extra))
        )

    plan: list[tuple[PageInfo, PageInfo, int]] = []
    for page, number in zip(front_pages, front_numbers):
        plan.append((page, back_by_number[number], number))
    return plan


def _copy_strip_at(
    src: BinaryIO, offset: int, byte_count: int, page_index: int, dst: BinaryIO
) -> None:
    """把源文件 offset 处的 byte_count 字节条带分块拷贝到 dst。"""
    src.seek(offset)
    remaining = byte_count
    while remaining > 0:
        chunk = src.read(min(_COPY_CHUNK, remaining))
        if not chunk:
            raise MergeError(
                f"第 {page_index + 1} 页条带在拷贝时提前结束（源文件被截断）"
            )
        dst.write(chunk)
        remaining -= len(chunk)


def pack_ifd(
    *,
    width: int,
    length: int,
    bits_per_sample: int,
    compression: int,
    photometric: int,
    samples_per_pixel: int,
    strip_offset: int,
    strip_count: int,
    next_ifd: int,
) -> bytes:
    """按统一小端打包输出页的 8 标签 IFD（单条带、单值）。"""
    values = {
        TAG_IMAGE_WIDTH: width,
        TAG_IMAGE_LENGTH: length,
        TAG_BITS_PER_SAMPLE: bits_per_sample,
        TAG_COMPRESSION: compression,
        TAG_PHOTOMETRIC: photometric,
        TAG_STRIP_OFFSETS: strip_offset,
        TAG_SAMPLES_PER_PIXEL: samples_per_pixel,
        TAG_STRIP_BYTE_COUNTS: strip_count,
    }
    # tag -> TIFF 字段类型（与源页允许的类型保持一致）
    types = {
        TAG_IMAGE_WIDTH: 4 if width > 0xFFFF else 3,
        TAG_IMAGE_LENGTH: 4 if length > 0xFFFF else 3,
        TAG_BITS_PER_SAMPLE: 3,
        TAG_COMPRESSION: 3,
        TAG_PHOTOMETRIC: 3,
        TAG_STRIP_OFFSETS: 4,
        TAG_SAMPLES_PER_PIXEL: 3,
        TAG_STRIP_BYTE_COUNTS: 4 if strip_count > 0xFFFF else 3,
    }
    out = bytearray()
    out += len(values).to_bytes(2, "little")
    for tag in sorted(values):
        ftype = types[tag]
        out += tag.to_bytes(2, "little")
        out += ftype.to_bytes(2, "little")
        out += (1).to_bytes(4, "little")  # count 恒为 1
        value = values[tag]
        if ftype == 3:  # SHORT，值在左前两字节，后两字节补 0
            if value > 0xFFFF:
                raise MergeError("内部错误：SHORT 值超界")
            out += value.to_bytes(2, "little") + b"\x00\x00"
        else:  # LONG
            out += value.to_bytes(4, "little")
    out += next_ifd.to_bytes(4, "little")
    assert len(out) == _IFD_BYTES
    return bytes(out)


def write_merged(
    plan: list[tuple[PageInfo, PageInfo, int]],
    front_fp: BinaryIO,
    back_fp: BinaryIO,
    out_fp: BinaryIO,
) -> int:
    """按合卷计划写出成品 TIFF，返回成品字节数。

    布局（全部一次顺序写）：8 字节头（先占位）→ 逐页条带 → 逐页 IFD。
    IFD 位置在条带全部落盘后才确定，最后回填头里的首个 IFD 偏移。
    """
    out_fp.write(b"\x00" * 8)  # 头部占位，最后回填
    output_pages: list[tuple[PageInfo, BinaryIO]] = []
    for front_page, back_page, _number in plan:
        output_pages.append((front_page, front_fp))
        output_pages.append((back_page, back_fp))
    if not output_pages:
        raise MergeError("合卷计划为空，没有可写出的页面")

    # (源页, 源文件, 源条带偏移, 源条带字节数, 成品中的条带偏移)
    placed: list[tuple[PageInfo, BinaryIO, int, int, int]] = []
    for page, src_fp in output_pages:
        src_offset = page.strip_offset
        src_count = page.strip_byte_count
        out_offset = out_fp.tell()
        _copy_strip_at(src_fp, src_offset, src_count, page.index, out_fp)
        if src_count % 2:  # TIFF 约定字对齐
            out_fp.write(b"\x00")
        if out_fp.tell() > _MAX_OUTPUT_SIZE - _IFD_BYTES * 2:
            raise MergeError("合卷成品超过经典 TIFF 的 4 GiB 上限")
        placed.append((page, src_fp, src_offset, src_count, out_offset))

    # IFD 连续排在所有条带之后，位置可提前算定，避免目录自指/越界
    ifd_region_start = out_fp.tell()
    total_ifd_bytes = len(placed) * _IFD_BYTES
    if ifd_region_start + total_ifd_bytes > _MAX_OUTPUT_SIZE:
        raise MergeError("合卷成品超过经典 TIFF 的 4 GiB 上限")
    ifd_positions = [ifd_region_start + i * _IFD_BYTES for i in range(len(placed))]
    for i, (page, _src_fp, _src_off, src_count, strip_offset) in enumerate(placed):
        next_ifd = ifd_positions[i + 1] if i + 1 < len(placed) else 0
        out_fp.write(
            pack_ifd(
                width=page.width,
                length=page.length,
                bits_per_sample=page.bits_per_sample,
                compression=page.compression,
                photometric=page.photometric,
                samples_per_pixel=page.samples_per_pixel,
                strip_offset=strip_offset,
                strip_count=src_count,
                next_ifd=next_ifd,
            )
        )

    total = out_fp.tell()
    out_fp.seek(0)
    header = b"II" + (42).to_bytes(2, "little") + ifd_positions[0].to_bytes(4, "little")
    out_fp.write(header)
    out_fp.seek(total)
    return total
