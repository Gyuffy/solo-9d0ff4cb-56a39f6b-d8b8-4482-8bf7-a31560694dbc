"""持久收卷、封存定版、发行与回收存储层。

存储模型
--------
* **条带对象库** ``objects/<sha256>``：只保存条带原始字节（未压缩或 PackBits
  编码后的字节，原样保存，不含 TIFF 对齐填充）。对象名即内容摘要，天然去重、
  不可变，因此不同批次里完全相同的条带只占一份空间。
* **收卷批次** ``batches/<批次号>.json``：一次上传确认后的逐页索引
  （纸号、正/背、条带对象摘要、宽高、压缩方式等）。只有 JSON 原子落盘后
  该批才算“已确认”；上传暂存目录与半写文件一律不算数。
* **有效版本** ``versions/<版本号>.json``：封存时按纸号升序、先正后背
  固定下的逐页对象引用及成品 TIFF 布局。版本不复制条带，导出时按摘要
  流式组装；对象不可变，故旧版字节永远与封存时一致。
* **作废版本** ``invalidated/<版本号>.json``：只留一条作废记录，不再被
  回收器视为引用。

崩溃一致性
----------
所有元数据都先写同目录 ``.tmp-*`` 文件、``fsync`` 后用 ``os.replace`` 原子
改名；启动时删除暂存目录与 ``.tmp-*`` 断尾文件。任何“写了一半”的状态都
不会成为已确认结果，连续重启只认已提交的批次与版本。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from typing import BinaryIO, Iterator

from .tiff import scan_tiff

FRONT = "front"
BACK = "back"
SIDES = (FRONT, BACK)
_SIDE_LABEL = {FRONT: "正面", BACK: "背面"}

_COPY_CHUNK = 64 * 1024
_MAX_OUTPUT_SIZE = 0xFFFFFFFF
_IFD_BYTES = 2 + 8 * 12 + 4

_VERSION_RE = re.compile(r"^v(\d{6,})$")
_BATCH_RE = re.compile(r"^b(\d{8})-[0-9a-f]{12}$")
_OBJECT_RE = re.compile(r"^[0-9a-f]{64}$")


class ArchiveError(Exception):
    """收卷/封存/回收条件不满足，消息可直接展示给用户。"""


@dataclass(frozen=True)
class StoredPage:
    """已确认的一页：条带对象引用与导出所需属性。"""

    paper: int
    side: str
    batch_id: str
    sha: str
    byte_count: int
    width: int
    length: int
    bits_per_sample: int
    compression: int
    photometric: int
    samples_per_pixel: int

    def to_json(self) -> dict:
        return {
            "paper": self.paper,
            "side": self.side,
            "batch": self.batch_id,
            "sha256": self.sha,
            "byte_count": self.byte_count,
            "width": self.width,
            "length": self.length,
            "bits_per_sample": self.bits_per_sample,
            "compression": self.compression,
            "photometric": self.photometric,
            "samples_per_pixel": self.samples_per_pixel,
        }

    @classmethod
    def from_json(cls, raw: dict) -> "StoredPage":
        return cls(
            paper=int(raw["paper"]),
            side=str(raw["side"]),
            batch_id=str(raw["batch"]),
            sha=str(raw["sha256"]),
            byte_count=int(raw["byte_count"]),
            width=int(raw["width"]),
            length=int(raw["length"]),
            bits_per_sample=int(raw["bits_per_sample"]),
            compression=int(raw["compression"]),
            photometric=int(raw["photometric"]),
            samples_per_pixel=int(raw["samples_per_pixel"]),
        )


def load_pages_from_tiff(path: str) -> list[dict]:
    """扫描上传的经典 TIFF，返回逐页小字典；结构问题抛 :class:`TIFFError`。"""
    with open(path, "rb") as fp:
        pages = scan_tiff(fp, os.fstat(fp.fileno()).st_size)
    return [
        {
            "index": p.index,
            "strip_offset": p.strip_offset,
            "strip_byte_count": p.strip_byte_count,
            "width": p.width,
            "length": p.length,
            "bits_per_sample": p.bits_per_sample,
            "compression": p.compression,
            "photometric": p.photometric,
            "samples_per_pixel": p.samples_per_pixel,
        }
        for p in pages
    ]


class Archive:
    """线程安全的持久档案库；所有大文件读写都是 64 KiB 分块流式。"""

    def __init__(self, root: str, *, recover: bool = True):
        self.root = os.path.abspath(root)
        self.objects_dir = os.path.join(self.root, "objects")
        self.batches_dir = os.path.join(self.root, "batches")
        self.versions_dir = os.path.join(self.root, "versions")
        self.invalid_dir = os.path.join(self.root, "invalidated")
        self.ops_dir = os.path.join(self.root, "ops")
        self._lock = threading.RLock()
        self._pinned: dict[str, int] = {}
        self._index: dict[tuple[int, str], StoredPage] = {}
        self._seq = 0
        for path in (
            self.objects_dir,
            self.batches_dir,
            self.versions_dir,
            self.invalid_dir,
            self.ops_dir,
        ):
            os.makedirs(path, exist_ok=True)
        if recover:
            self.recover()
        self._load_index()

    # ------------------------------------------------------------------ 路径
    def _object_path(self, sha: str) -> str:
        if not _OBJECT_RE.match(sha):
            raise ArchiveError(f"非法的对象摘要：{sha!r}")
        return os.path.join(self.objects_dir, sha)

    def _batch_path(self, batch_id: str) -> str:
        if not _BATCH_RE.match(batch_id):
            raise ArchiveError(f"非法的批次号：{batch_id!r}")
        return os.path.join(self.batches_dir, batch_id + ".json")

    def _version_path(self, version: str) -> str:
        if not _VERSION_RE.match(version):
            raise ArchiveError(f"非法的版本号：{version!r}")
        return os.path.join(self.versions_dir, version + ".json")

    # -------------------------------------------------------------- 原子落盘
    @staticmethod
    def _atomic_write_json(path: str, payload: dict) -> None:
        directory = os.path.dirname(path)
        tmp = os.path.join(directory, f".tmp-{uuid.uuid4().hex}")
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            with open(tmp, "wb") as fp:
                fp.write(data)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp, path)
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @staticmethod
    def _read_json(path: str) -> dict | None:
        try:
            with open(path, "rb") as fp:
                return json.loads(fp.read().decode("utf-8"))
        except (OSError, ValueError):
            return None

    # ------------------------------------------------------------ 启动恢复
    def recover(self) -> None:
        """清理半写断尾文件与上传暂存；不触碰已提交的批次/版本。

        连续重启只认“完整 JSON + 原子改名”提交的批次与版本；这里删除
        改名前的 .tmp-* 断尾、上传暂存目录，以及无法解析的半写批次索引。
        """
        with self._lock:
            for directory in (self.batches_dir, self.versions_dir, self.invalid_dir):
                for name in os.listdir(directory):
                    path = os.path.join(directory, name)
                    if name.startswith(".tmp-"):
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
                    elif directory == self.batches_dir and name.endswith(".json"):
                        # 半写批次：文件名合法但内容不完整，绝不是已确认结果
                        if self._read_json(path) is None:
                            try:
                                os.unlink(path)
                            except OSError:
                                pass
            for name in os.listdir(self.ops_dir):
                path = os.path.join(self.ops_dir, name)
                try:
                    if os.path.isdir(path):
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        os.unlink(path)
                except OSError:
                    pass
            # 未提交的暂存对象（直接写在 objects/ 下的 .tmp-*）
            for name in os.listdir(self.objects_dir):
                if name.startswith(".tmp-"):
                    try:
                        os.unlink(os.path.join(self.objects_dir, name))
                    except OSError:
                        pass

    # ------------------------------------------------------------ 读取状态
    def _iter_batch_files(self) -> Iterator[tuple[str, dict]]:
        for name in sorted(os.listdir(self.batches_dir)):
            if not name.endswith(".json") or name.startswith(".tmp-"):
                continue
            batch_id = name[: -len(".json")]
            if not _BATCH_RE.match(batch_id):
                continue
            raw = self._read_json(os.path.join(self.batches_dir, name))
            if raw is None:
                continue
            yield batch_id, raw

    def _load_index(self) -> None:
        """启动时由已提交批次重建在编面索引；批次号字典序即提交先后。"""
        index: dict[tuple[int, str], StoredPage] = {}
        highest = 0
        for batch_id, raw in self._iter_batch_files():
            match = _BATCH_RE.match(batch_id)
            if match:
                highest = max(highest, int(match.group(1)))
            try:
                for entry in raw.get("pages", []):
                    page = StoredPage.from_json(entry)
                    index[(page.paper, page.side)] = page
            except (KeyError, TypeError, ValueError):
                continue  # 损坏/半写的批次不参与
        self._index = index
        self._seq = highest

    def _latest_pages(self) -> dict[tuple[int, str], StoredPage]:
        """当前在编面（每个纸号每面只认最后确认的批次）。"""
        return dict(self._index)

    def state(self) -> dict:
        """返回当前在编面的配齐情况。"""
        with self._lock:
            latest = self._latest_pages()
        papers = sorted({paper for paper, _side in latest})
        rows = []
        missing_faces: list[tuple[int, str]] = []
        for paper in papers:
            have = [side for side in SIDES if (paper, side) in latest]
            for side in SIDES:
                if side not in have:
                    missing_faces.append((paper, side))
            rows.append({"paper": paper, "front": FRONT in have, "back": BACK in have})
        return {
            "papers": papers,
            "rows": rows,
            "faces": len(latest),
            "missing_faces": missing_faces,
            "complete": bool(papers) and not missing_faces,
        }

    # ------------------------------------------------------------ 收卷提交
    def commit_batch(
        self,
        side: str,
        numbers: list[int],
        tiff_path: str,
        batch_pages: list[dict],
    ) -> dict:
        """把通过全部校验的一批页原子收入档案；任何异常都不改动已收纸面。"""
        if side not in SIDES:
            raise ArchiveError("面别必须是正面（front）或背面（back）")
        if len(numbers) != len(batch_pages):
            raise ArchiveError(
                f"纸号 {len(numbers)} 条与页数 {len(batch_pages)} 不一致"
            )
        if not numbers:
            raise ArchiveError("批次不能为空：至少要有 1 页")
        seen: dict[int, int] = {}
        for i, number in enumerate(numbers):
            if number in seen:
                raise ArchiveError(
                    f"批内纸号 {number} 重号（第 {seen[number] + 1} 页与"
                    f"第 {i + 1} 页）"
                )
            seen[number] = i

        # 先复制条带为不可变对象，再写批次索引；中途崩溃最多留下孤儿对象，
        # 不会被任何已确认批次引用，后续回收即可清理。
        with self._lock:
            entries: list[StoredPage] = []
            self._seq += 1
            batch_id = f"b{self._seq:08d}-" + uuid.uuid4().hex[:12]
            with open(tiff_path, "rb") as src:
                for i, (number, page) in enumerate(zip(numbers, batch_pages)):
                    sha = self._store_strip(
                        src,
                        int(page["strip_offset"]),
                        int(page["strip_byte_count"]),
                        page_index=i,
                    )
                    entries.append(
                        StoredPage(
                            paper=number,
                            side=side,
                            batch_id=batch_id,
                            sha=sha,
                            byte_count=int(page["strip_byte_count"]),
                            width=int(page["width"]),
                            length=int(page["length"]),
                            bits_per_sample=int(page["bits_per_sample"]),
                            compression=int(page["compression"]),
                            photometric=int(page["photometric"]),
                            samples_per_pixel=int(page["samples_per_pixel"]),
                        )
                    )
            manifest = {
                "batch": batch_id,
                "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "side": side,
                "page_count": len(entries),
                "pages": [e.to_json() for e in entries],
            }
            # 批次索引是唯一提交点；它出现前，上面的对象都不算数。
            self._atomic_write_json(self._batch_path(batch_id), manifest)
            for entry in entries:
                self._index[(entry.paper, entry.side)] = entry
        return manifest

    def _store_strip(
        self, src: BinaryIO, offset: int, byte_count: int, page_index: int
    ) -> str:
        src.seek(offset)
        tmp = os.path.join(self.objects_dir, ".tmp-" + uuid.uuid4().hex)
        digest = hashlib.sha256()
        remaining = byte_count
        try:
            with open(tmp, "wb") as dst:
                while remaining > 0:
                    chunk = src.read(min(_COPY_CHUNK, remaining))
                    if not chunk:
                        raise ArchiveError(
                            f"第 {page_index + 1} 页条带在拷贝时提前结束（文件被截断）"
                        )
                    digest.update(chunk)
                    dst.write(chunk)
                    remaining -= len(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            sha = digest.hexdigest()
            final = self._object_path(sha)
            if os.path.exists(final):
                os.unlink(tmp)  # 内容相同，复用既有对象
            else:
                os.replace(tmp, final)
            return sha
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # ------------------------------------------------------------ 封存定版
    def _next_version(self) -> str:
        highest = 0
        for directory in (self.versions_dir, self.invalid_dir):
            for name in os.listdir(directory):
                match = _VERSION_RE.match(name[: -len(".json")]) if name.endswith(".json") else None
                if match:
                    highest = max(highest, int(match.group(1)))
        return f"v{highest + 1:06d}"

    def seal(self) -> dict:
        """按纸号升序、先正后背封存当前在编面；缺面时不产生版本。"""
        with self._lock:
            latest = self._latest_pages()
            if not latest:
                raise ArchiveError("尚未收卷：至少先上传一个批次才能封存")
            papers = sorted({paper for paper, _side in latest})
            missing: list[tuple[int, str]] = [
                (paper, side)
                for paper in papers
                for side in SIDES
                if (paper, side) not in latest
            ]
            if missing:
                raise ArchiveError(
                    "缺面，不能封存："
                    + "、".join(
                        f"纸号 {paper} 缺{_SIDE_LABEL[side]}" for paper, side in missing
                    )
                )
            ordered: list[StoredPage] = []
            for paper in papers:
                ordered.append(latest[(paper, FRONT)])
                ordered.append(latest[(paper, BACK)])

            offset = 8  # 头部占 8 字节，条带从其后开始
            layout: list[dict] = []
            for page in ordered:
                object_path = self._object_path(page.sha)
                if not os.path.isfile(object_path):
                    raise ArchiveError(
                        f"条带对象 {page.sha[:12]}… 缺失，不能封存；请重新收卷该面"
                    )
                if os.path.getsize(object_path) != page.byte_count:
                    raise ArchiveError(
                        f"条带对象 {page.sha[:12]}… 长度不符，存储已损坏"
                    )
                layout.append(
                    {
                        **page.to_json(),
                        "strip_offset": offset,
                        "strip_byte_count": page.byte_count,
                    }
                )
                offset += page.byte_count + (page.byte_count % 2)
            if offset + len(layout) * _IFD_BYTES > _MAX_OUTPUT_SIZE:
                raise ArchiveError("成品超过经典 TIFF 的 4 GiB 上限")
            version = self._next_version()
            manifest = {
                "version": version,
                "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "papers": papers,
                "page_count": len(layout),
                "total_size": offset + len(layout) * _IFD_BYTES,
                "pages": layout,
            }
            # 版本清单是唯一提交点；条带只被引用、不复制。
            self._atomic_write_json(self._version_path(version), manifest)
            return manifest

    # ------------------------------------------------------------ 版本操作
    def list_versions(self) -> list[dict]:
        with self._lock:
            out = []
            for name in sorted(os.listdir(self.versions_dir)):
                if not name.endswith(".json") or name.startswith(".tmp-"):
                    continue
                raw = self._read_json(os.path.join(self.versions_dir, name))
                if raw is None:
                    continue
                out.append(
                    {
                        "version": raw.get("version", name[:-5]),
                        "created": raw.get("created", ""),
                        "papers": raw.get("papers", []),
                        "page_count": raw.get("page_count", 0),
                        "total_size": raw.get("total_size", 0),
                    }
                )
            return out

    def load_version(self, version: str, *, valid_only: bool = True) -> dict:
        if valid_only:
            raw = self._read_json(self._version_path(version))
        else:
            raw = self._read_json(self._version_path(version))
            if raw is None:
                raw = self._read_json(
                    os.path.join(self.invalid_dir, version + ".json")
                )
        if raw is None:
            raise ArchiveError(f"版本 {version} 不存在" + ("或已作废" if valid_only else ""))
        return raw

    def invalidate(self, version: str) -> dict:
        """作废版本：先原子留下作废记录，再移除有效版本清单。

        提交点是移除 ``versions/<v>.json``；若中途崩溃，版本仍在有效目录，
        回收仍按引用保护其对象，不产生悬空引用。
        """
        with self._lock:
            path = self._version_path(version)
            raw = self._read_json(path)
            if raw is None:
                raise ArchiveError(f"版本 {version} 不存在或已作废")
            raw = dict(raw)
            raw["invalidated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self._atomic_write_json(
                os.path.join(self.invalid_dir, version + ".json"), raw
            )
            os.unlink(path)
            dir_fd = os.open(self.versions_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return raw

    # ------------------------------------------------------------ 导出流
    def pin_version(self, manifest: dict) -> None:
        """下载开始时固定版本引用的对象，回收不得删除它们。"""
        with self._lock:
            for page in manifest["pages"]:
                sha = page["sha256"]
                self._pinned[sha] = self._pinned.get(sha, 0) + 1

    def unpin_version(self, manifest: dict) -> None:
        with self._lock:
            for page in manifest["pages"]:
                sha = page["sha256"]
                remaining = self._pinned.get(sha, 0) - 1
                if remaining > 0:
                    self._pinned[sha] = remaining
                else:
                    self._pinned.pop(sha, None)

    def export_version(self, manifest: dict, out: BinaryIO) -> int:
        """把版本按封存布局顺序流式写成经典 TIFF，返回字节数。

        头部 8 字节先于条带计算好（条带区起点与总长在封存清单里），
        因此不依赖回退 seek，可直接写向 socket 或文件。
        """
        pages = manifest["pages"]
        total_size = int(manifest["total_size"])
        ifd_start = total_size - len(pages) * _IFD_BYTES
        out.write(
            b"II" + (42).to_bytes(2, "little") + ifd_start.to_bytes(4, "little")
        )
        written = 8
        for page in pages:
            object_path = self._object_path(str(page["sha256"]))
            try:
                src = open(object_path, "rb")
            except OSError:
                raise ArchiveError(
                    f"条带对象 {str(page['sha256'])[:12]}… 已被回收，无法导出"
                )
            with src:
                remaining = int(page["strip_byte_count"])
                while remaining > 0:
                    chunk = src.read(min(_COPY_CHUNK, remaining))
                    if not chunk:
                        raise ArchiveError(
                            f"条带对象 {str(page['sha256'])[:12]}… 长度不符"
                        )
                    out.write(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
            if int(page["strip_byte_count"]) % 2:
                out.write(b"\x00")
                written += 1
        if written != ifd_start:
            raise ArchiveError("内部错误：条带区长度与封存布局不一致")

        from .merger import pack_ifd

        for i, page in enumerate(pages):
            next_ifd = ifd_start + (i + 1) * _IFD_BYTES if i + 1 < len(pages) else 0
            out.write(
                pack_ifd(
                    width=int(page["width"]),
                    length=int(page["length"]),
                    bits_per_sample=int(page["bits_per_sample"]),
                    compression=int(page["compression"]),
                    photometric=int(page["photometric"]),
                    samples_per_pixel=int(page["samples_per_pixel"]),
                    strip_offset=int(page["strip_offset"]),
                    strip_count=int(page["strip_byte_count"]),
                    next_ifd=next_ifd,
                )
            )
            written += _IFD_BYTES
        if written != total_size:
            raise ArchiveError("内部错误：成品长度与封存布局不一致")
        return total_size

    # ------------------------------------------------------------ 在线回收
    def recycle(self) -> dict:
        """删掉在编面与有效版均不引用的数据；在途下载的固定对象受保护。

        除条带对象外，已被更新批次取代、且不被任何有效版或固定中的下载
        引用的旧批次索引也一并删除，避免历史批次清单长期占用。
        """
        with self._lock:
            referenced: set[str] = set()
            for page in self._index.values():
                referenced.add(page.sha)
            for version in self.list_versions():
                raw = self._read_json(self._version_path(version["version"]))
                if raw is None:
                    continue
                for page in raw.get("pages", []):
                    referenced.add(str(page.get("sha256")))
            referenced.update(self._pinned)
            live_batches = {page.batch_id for page in self._index.values()}

            removed = 0
            freed = 0
            for name in os.listdir(self.objects_dir):
                if name.startswith(".tmp-"):
                    continue
                path = os.path.join(self.objects_dir, name)
                if name in referenced or not os.path.isfile(path):
                    continue
                try:
                    size = os.path.getsize(path)
                    os.unlink(path)
                except OSError:
                    continue
                removed += 1
                freed += size

            # 已不在编的旧批次索引：其引用的条带对象已被上面的回收判断覆盖，
            # 这里删清单不改变任何仍被引用的数据。
            for name in os.listdir(self.batches_dir):
                if not name.endswith(".json") or name.startswith(".tmp-"):
                    continue
                batch_id = name[: -len(".json")]
                if batch_id in live_batches:
                    continue
                path = os.path.join(self.batches_dir, name)
                try:
                    size = os.path.getsize(path)
                    os.unlink(path)
                except OSError:
                    continue
                freed += size

            # 回收顺带清掉半写断尾（ops 下没有任何已确认内容）
            for name in os.listdir(self.ops_dir):
                path = os.path.join(self.ops_dir, name)
                try:
                    if os.path.isdir(path):
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        os.unlink(path)
                except OSError:
                    pass
        return {
            "removed_objects": removed,
            "freed_bytes": freed,
            "referenced_objects": len(referenced),
        }

    def disk_usage(self) -> int:
        """数据目录实际占用（递归文件字节数）。"""
        total = 0
        for base, _dirs, files in os.walk(self.root):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(base, name))
                except OSError:
                    pass
        return total


# ------------------------------------------------------------------ 辅助函数


def archive_root_from_env() -> str:
    return os.environ.get("ARCHIVE_DIR", "/data/archive")


def parse_side(text: str) -> str:
    value = (text or "").strip().lower()
    aliases = {"front": FRONT, "f": FRONT, "正面": FRONT, "back": BACK, "b": BACK, "背面": BACK}
    if value not in aliases:
        raise ArchiveError("面别必须填写 front（正面）或 back（背面）")
    return aliases[value]
