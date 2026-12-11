"""经典 TIFF（TIFF Classic, 32 位偏移）目录的流式解析与严格校验。

设计要点
--------
* 只读取 TIFF 头 / IFD / 标签值，整页像素与条带内容从不载入内存，
  解析 128 MiB 文件的内存占用为常数级（仅若干字节结构 + 每页小元组）。
* 支持两卷不同字节序（II 小端 / MM 大端），调用方按页的 endian 自行解码。
* 只接受题目约定的输入：每页一条带的 8 位灰度经典 TIFF，
  条带未压缩（compression=1）或 PackBits（compression=32773）。
* 任何结构异常都抛出 :class:`TIFFError`，由上层转成网页错误说明，不出成品。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import BinaryIO

# 允许出现的标签白名单（其余标签对本应用没有明确语义，直接拒绝）
TAG_IMAGE_WIDTH = 256
TAG_IMAGE_LENGTH = 257
TAG_BITS_PER_SAMPLE = 258
TAG_COMPRESSION = 259
TAG_PHOTOMETRIC = 262
TAG_STRIP_OFFSETS = 273
TAG_SAMPLES_PER_PIXEL = 277
TAG_STRIP_BYTE_COUNTS = 278

_ALLOWED_TAGS = frozenset(
    {
        TAG_IMAGE_WIDTH,
        TAG_IMAGE_LENGTH,
        TAG_BITS_PER_SAMPLE,
        TAG_COMPRESSION,
        TAG_PHOTOMETRIC,
        TAG_STRIP_OFFSETS,
        TAG_SAMPLES_PER_PIXEL,
        TAG_STRIP_BYTE_COUNTS,
    }
)

# TIFF 字段类型 -> (大小, struct 字符)
_TYPE_INFO = {
    1: (1, "B"),  # BYTE
    3: (2, "H"),  # SHORT
    4: (4, "I"),  # LONG
}

# 每个允许标签允许使用的字段类型
_TAG_TYPES = {
    TAG_IMAGE_WIDTH: (3, 4),
    TAG_IMAGE_LENGTH: (3, 4),
    TAG_BITS_PER_SAMPLE: (3,),
    TAG_COMPRESSION: (3,),
    TAG_PHOTOMETRIC: (3,),
    TAG_STRIP_OFFSETS: (4,),
    TAG_SAMPLES_PER_PIXEL: (3,),
    TAG_STRIP_BYTE_COUNTS: (3, 4),
}

_REQUIRED_TAGS = frozenset(_ALLOWED_TAGS)

# 单页结构上限，防止恶意目录条目耗尽内存
_MAX_IFD_ENTRIES = 4096


class TIFFError(Exception):
    """TIFF 结构不符合约定，消息可直接展示给用户。"""


@dataclass
class PageInfo:
    """一页（一个 IFD）的目录信息，全部是小标量，不含像素。"""

    index: int  # 0 基页码
    endian: str  # "<" 小端 / ">" 大端
    width: int
    length: int  # 图像高度
    bits_per_sample: int
    compression: int  # 1=未压缩, 32773=PackBits
    photometric: int
    samples_per_pixel: int
    strip_offset: int
    strip_byte_count: int
    tags: dict[int, int] = field(default_factory=dict)


def _read_exact(fp: BinaryIO, size: int, what: str) -> bytes:
    data = fp.read(size)
    if len(data) != size:
        raise TIFFError(f"文件在读取{what}时提前结束，疑似截断")
    return data


def _u16(endian: str, raw: bytes) -> int:
    return int.from_bytes(raw, "little" if endian == "<" else "big")


def _u32(endian: str, raw: bytes) -> int:
    return int.from_bytes(raw, "little" if endian == "<" else "big")


def scan_tiff(fp: BinaryIO, file_size: int) -> list[PageInfo]:
    """扫描整个经典 TIFF，返回逐页 :class:`PageInfo`。

    会完整走完 IFD 链并做结构校验；条带像素内容不在此处读取。
    """
    header = _read_exact(fp, 8, "TIFF 头")
    bo = header[0:2]
    if bo == b"II":
        endian = "<"
    elif bo == b"MM":
        endian = ">"
    else:
        raise TIFFError("字节序标记既不是 II（小端）也不是 MM（大端），不是经典 TIFF")
    if _u16(endian, header[2:4]) != 42:
        raise TIFFError("TIFF 魔数（第 3-4 字节）不是 42，可能是 BigTIFF 或非 TIFF 文件")
    first_ifd = _u32(endian, header[4:8])
    if first_ifd == 0:
        raise TIFFError("首个 IFD 偏移为 0，文件中没有任何页面")
    if first_ifd >= file_size:
        raise TIFFError("首个 IFD 偏移超出文件范围，文件可能被截断")

    pages: list[PageInfo] = []
    seen_offsets: set[int] = set()
    ifd_offset = first_ifd

    while ifd_offset != 0:
        if ifd_offset in seen_offsets:
            raise TIFFError(f"页目录（IFD）成环：偏移 {ifd_offset} 被重复指向")
        seen_offsets.add(ifd_offset)
        if ifd_offset + 2 > file_size:
            raise TIFFError(f"IFD 偏移 {ifd_offset} 超出文件范围，文件可能被截断")
        fp.seek(ifd_offset)
        entry_count = _u16(endian, _read_exact(fp, 2, "IFD 条目数"))
        if entry_count == 0:
            raise TIFFError(f"偏移 {ifd_offset} 处的 IFD 没有任何标签")
        if entry_count > _MAX_IFD_ENTRIES:
            raise TIFFError(f"IFD 条目数 {entry_count} 超过上限 {_MAX_IFD_ENTRIES}")

        entries: list[tuple[int, int, int, int, bytes]] = []
        entry_start = ifd_offset + 2
        if entry_start + entry_count * 12 > file_size:
            raise TIFFError("IFD 条目区域超出文件范围，目录被截断")
        seen_tags: set[int] = set()
        for _ in range(entry_count):
            raw = _read_exact(fp, 12, "IFD 条目")
            tag = _u16(endian, raw[0:2])
            ftype = _u16(endian, raw[2:4])
            count = _u32(endian, raw[4:8])
            value_field = raw[8:12]
            if tag not in _ALLOWED_TAGS:
                raise TIFFError(
                    f"第 {len(pages) + 1} 页含本应用不支持的标签 {tag}；"
                    "仅接受基础灰度单条带标签集合"
                )
            if tag in seen_tags:
                raise TIFFError(f"第 {len(pages) + 1} 页标签 {tag} 重复出现")
            seen_tags.add(tag)
            if ftype not in _TAG_TYPES[tag]:
                raise TIFFError(
                    f"第 {len(pages) + 1} 页标签 {tag} 使用了不支持的字段类型 {ftype}"
                )
            if ftype not in _TYPE_INFO:
                raise TIFFError(f"标签 {tag} 的字段类型 {ftype} 不受支持")
            if count != 1:
                raise TIFFError(
                    f"第 {len(pages) + 1} 页标签 {tag} 的值数量为 {count}，"
                    "本应用只接受单值标签（每页一条带）"
                )
            entries.append((tag, ftype, count, 0, value_field))

        next_raw = _read_exact(fp, 4, "下一 IFD 偏移")
        next_ifd = _u32(endian, next_raw)
        if next_ifd != 0 and next_ifd >= file_size:
            raise TIFFError(f"下一 IFD 偏移 {next_ifd} 超出文件范围")

        tags: dict[int, int] = {}
        for tag, ftype, _count, _i, value_field in entries:
            type_size, _fmt = _TYPE_INFO[ftype]
            if type_size <= 4:
                raw_value = value_field[:type_size]
            else:  # 当前白名单里走不到这里，保留通用处理
                ptr = _u32(endian, value_field)
                if ptr + type_size > file_size:
                    raise TIFFError(f"标签 {tag} 的值偏移 {ptr} 越界")
                fp.seek(ptr)
                raw_value = _read_exact(fp, type_size, f"标签 {tag} 的值")
            tags[tag] = int.from_bytes(
                raw_value, "little" if endian == "<" else "big"
            )

        missing = _REQUIRED_TAGS - tags.keys()
        if missing:
            raise TIFFError(
                f"第 {len(pages) + 1} 页缺少必需标签："
                + ", ".join(str(t) for t in sorted(missing))
            )

        width = tags[TAG_IMAGE_WIDTH]
        length = tags[TAG_IMAGE_LENGTH]
        bits = tags[TAG_BITS_PER_SAMPLE]
        compression = tags[TAG_COMPRESSION]
        photometric = tags[TAG_PHOTOMETRIC]
        samples = tags[TAG_SAMPLES_PER_PIXEL]
        offset = tags[TAG_STRIP_OFFSETS]
        byte_count = tags[TAG_STRIP_BYTE_COUNTS]

        if width <= 0 or length <= 0:
            raise TIFFError(f"第 {len(pages) + 1} 页图像宽或高为 0")
        if bits != 8:
            raise TIFFError(
                f"第 {len(pages) + 1} 页 BitsPerSample={bits}，只接受 8 位灰度"
            )
        if samples != 1:
            raise TIFFError(
                f"第 {len(pages) + 1} 页 SamplesPerPixel={samples}，只接受单通道灰度"
            )
        if photometric not in (0, 1):
            raise TIFFError(
                f"第 {len(pages) + 1} 页 PhotometricInterpretation={photometric}，"
                "只接受 0（WhiteIsZero）或 1（BlackIsZero）"
            )
        if compression not in (1, 32773):
            raise TIFFError(
                f"第 {len(pages) + 1} 页压缩方式 {compression} 不受支持，"
                "只接受未压缩(1)或 PackBits(32773)"
            )
        if byte_count <= 0:
            raise TIFFError(f"第 {len(pages) + 1} 页 StripByteCounts 为 0")
        if offset >= file_size or offset + byte_count > file_size:
            raise TIFFError(
                f"第 {len(pages) + 1} 页条带越界："
                f"偏移 {offset}、字节数 {byte_count}，文件大小 {file_size}"
            )
        if compression == 1:
            expected = width * length  # 8 位、单采样、单条带、无填充
            if byte_count != expected:
                raise TIFFError(
                    f"第 {len(pages) + 1} 页未压缩条带字节数 {byte_count} "
                    f"与宽×高 {width}×{length}={expected} 不符"
                )

        pages.append(
            PageInfo(
                index=len(pages),
                endian=endian,
                width=width,
                length=length,
                bits_per_sample=bits,
                compression=compression,
                photometric=photometric,
                samples_per_pixel=samples,
                strip_offset=offset,
                strip_byte_count=byte_count,
                tags=tags,
            )
        )
        ifd_offset = next_ifd

    return pages
