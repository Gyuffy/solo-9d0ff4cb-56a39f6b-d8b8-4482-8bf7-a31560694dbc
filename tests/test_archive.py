"""持久收卷 / 封存 / 回收的单元测试（标准库 unittest）。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.archive import Archive, ArchiveError, load_pages_from_tiff  # noqa: E402
from app.tiff import scan_tiff  # noqa: E402

sys.path.insert(
    0,
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"),
)
from generate_sample import build_tiff, page_pixels  # noqa: E402


class ArchiveTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "archive")
        self.archive = Archive(self.root)

    def _roll(self, name: str, pixels: list[bytes], endian: str = "<") -> str:
        path = os.path.join(self.tmp, name)
        build_tiff(path, endian, pixels)
        return path

    def _commit(self, side: str, numbers: list[int], seeds: list[int]) -> str:
        path = self._roll(
            f"{side}-{len(os.listdir(self.tmp))}.tif",
            [page_pixels(seed, side == "back") for seed in seeds],
        )
        self.archive.commit_batch(
            side, numbers, path, load_pages_from_tiff(path)
        )
        return path

    def _export(self, manifest: dict) -> bytes:
        out = os.path.join(self.tmp, f"{manifest['version']}.tif")
        with open(out, "wb") as fp:
            self.archive.export_version(manifest, fp)
        with open(out, "rb") as fp:
            return fp.read()


class CommitTests(ArchiveTestBase):
    def test_replace_same_face_keeps_other_side(self) -> None:
        self._commit("front", [1, 2], [10, 20])
        self._commit("back", [2, 1], [30, 40])
        state = self.archive.state()
        self.assertTrue(state["complete"])
        # 重传纸号 1 正面，只换该面
        self._commit("front", [1], [99])
        manifest = self.archive.seal()
        data = self._export(manifest)
        path = os.path.join(self.tmp, "check.tif")
        with open(path, "wb") as fp:
            fp.write(data)
        with open(path, "rb") as fp:
            pages = scan_tiff(fp, len(data))
            self.assertEqual(len(pages), 4)
            fp.seek(pages[0].strip_offset)
            self.assertEqual(
                fp.read(pages[0].strip_byte_count), page_pixels(99, False)
            )
            fp.seek(pages[1].strip_offset)
            self.assertEqual(
                fp.read(pages[1].strip_byte_count), page_pixels(40, True)
            )

    def test_duplicate_in_batch_rejected_atomically(self) -> None:
        self._commit("front", [1, 2], [1, 2])
        before = self.archive.state()
        path = self._roll("dup.tif", [page_pixels(1, False), page_pixels(2, False)])
        with self.assertRaisesRegex(ArchiveError, "重号"):
            self.archive.commit_batch(
                "front", [3, 3], path, load_pages_from_tiff(path)
            )
        self.assertEqual(self.archive.state(), before)

    def test_count_mismatch_rejected(self) -> None:
        path = self._roll("two.tif", [page_pixels(1, False), page_pixels(2, False)])
        pages = load_pages_from_tiff(path)
        with self.assertRaisesRegex(ArchiveError, "页数"):
            self.archive.commit_batch("front", [1, 2, 3], path, pages)

    def test_empty_batch_rejected(self) -> None:
        # 空批次不经过 TIFF 扫描，直接验证提交层拒绝
        with self.assertRaisesRegex(ArchiveError, "不能为空"):
            self.archive.commit_batch("front", [], "", [])

    def test_bad_side_rejected(self) -> None:
        path = self._roll("one.tif", [page_pixels(1, False)])
        with self.assertRaisesRegex(ArchiveError, "面别"):
            self.archive.commit_batch(
                "sideways", [1], path, load_pages_from_tiff(path)
            )


class SealTests(ArchiveTestBase):
    def test_seal_requires_nonempty_and_complete(self) -> None:
        with self.assertRaisesRegex(ArchiveError, "尚未收卷"):
            self.archive.seal()
        self._commit("front", [1, 2], [1, 2])
        with self.assertRaisesRegex(ArchiveError, "缺面"):
            self.archive.seal()
        self._commit("back", [2, 3], [3, 4])
        with self.assertRaisesRegex(ArchiveError, "缺面"):
            self.archive.seal()
        self._commit("back", [1], [5])
        # 纸号 3 只有背面，必须补正面后才能封存
        with self.assertRaisesRegex(ArchiveError, "纸号 3 缺正面"):
            self.archive.seal()
        self._commit("front", [3], [6])
        manifest = self.archive.seal()
        # 纸号升序、先正后背
        self.assertEqual(
            [(p["paper"], p["side"]) for p in manifest["pages"]],
            [(1, "front"), (1, "back"), (2, "front"), (2, "back"), (3, "front"), (3, "back")],
        )

    def test_sealed_bytes_stable_across_rescan(self) -> None:
        self._commit("front", [1, 2], [1, 2])
        self._commit("back", [1, 2], [3, 4])
        first = self.archive.seal()
        first_bytes = self._export(first)
        # 补交换面并封新版本
        self._commit("back", [2], [99])
        second = self.archive.seal()
        second_bytes = self._export(second)
        self.assertNotEqual(first_bytes, second_bytes)
        # 旧版重新导出逐字节一致
        self.assertEqual(self._export(first), first_bytes)
        self.assertEqual(first["pages"][3]["sha256"] != second["pages"][3]["sha256"], True)


class VersionTests(ArchiveTestBase):
    def _sealed(self) -> dict:
        self._commit("front", [1], [1])
        self._commit("back", [1], [2])
        return self.archive.seal()

    def test_invalidate_hides_version(self) -> None:
        manifest = self._sealed()
        self.archive.invalidate(manifest["version"])
        self.assertEqual(self.archive.list_versions(), [])
        with self.assertRaises(ArchiveError):
            self.archive.load_version(manifest["version"])
        with self.assertRaises(ArchiveError):
            self.archive.invalidate(manifest["version"])

    def test_recycle_keeps_committed_and_valid_versions(self) -> None:
        manifest = self._sealed()
        # 重传正面并封新版后作废新版：旧正面对象只被已作废版与旧版引用，
        # 旧版仍有效，所以还不能删；再作废旧版后旧正面对象可回收。
        self._commit("front", [1], [77])
        orphan_version = self.archive.seal()
        self.archive.invalidate(orphan_version["version"])
        self.archive.recycle()  # 旧版仍有效，旧对象必须保留
        self.assertTrue(self._export(manifest))
        self.archive.invalidate(manifest["version"])
        stats = self.archive.recycle()
        self.assertGreaterEqual(stats["removed_objects"], 1)
        # 在编面仍可封存导出
        self.assertTrue(self._export(self.archive.seal()))

    def test_pinned_objects_survive_recycle(self) -> None:
        manifest = self._sealed()
        self._commit("front", [1], [55])
        replacement = self.archive.seal()
        self.archive.invalidate(replacement["version"])
        self.archive.invalidate(manifest["version"])
        # 在途下载固定住旧版本，回收不得删除其对象
        self.archive.pin_version(manifest)
        self.archive.recycle()
        self.assertTrue(os.path.exists(
            os.path.join(self.archive.objects_dir, manifest["pages"][0]["sha256"])
        ))
        self.archive.unpin_version(manifest)
        self.archive.recycle()
        self.assertFalse(os.path.exists(
            os.path.join(self.archive.objects_dir, manifest["pages"][0]["sha256"])
        ))

    def test_export_detects_missing_object(self) -> None:
        manifest = self._sealed()
        os.unlink(
            os.path.join(self.archive.objects_dir, manifest["pages"][0]["sha256"])
        )
        out = os.path.join(self.tmp, "missing.tif")
        with open(out, "wb") as fp, self.assertRaisesRegex(ArchiveError, "回收"):
            self.archive.export_version(manifest, fp)


class RecoveryTests(ArchiveTestBase):
    def test_restart_only_accepts_committed(self) -> None:
        self._commit("front", [1], [1])
        self._commit("back", [1], [2])
        manifest = self.archive.seal()
        before = self.archive.state()
        # 强停残留：半写索引、暂存目录、半写对象
        with open(
            os.path.join(self.archive.batches_dir, ".tmp-dead"), "wb"
        ) as fp:
            fp.write(b'{"partial":')
        with open(
            os.path.join(self.archive.versions_dir, ".tmp-dead"), "wb"
        ) as fp:
            fp.write(b'{"partial":')
        with open(os.path.join(self.archive.objects_dir, ".tmp-dead"), "wb") as fp:
            fp.write(b"\x00" * 128)
        staging = os.path.join(self.archive.ops_dir, "staging-dead")
        os.makedirs(staging)
        with open(os.path.join(staging, "upload.tif"), "wb") as fp:
            fp.write(b"partial upload")
        with open(
            os.path.join(self.archive.batches_dir, "b99999999-deadbeef0000.json"),
            "w",
        ) as fp:
            fp.write('{"batch": "b99999999-deadbeef0000", "pages": [')

        restarted = Archive(self.root)
        self.assertEqual(restarted.state(), before)
        self.assertEqual(
            [v["version"] for v in restarted.list_versions()], [manifest["version"]]
        )
        for directory in (
            restarted.objects_dir,
            restarted.batches_dir,
            restarted.versions_dir,
            restarted.ops_dir,
        ):
            self.assertFalse(
                [n for n in os.listdir(directory) if n.startswith(".tmp-")],
                directory,
            )
        self.assertFalse(
            os.path.exists(
                os.path.join(restarted.batches_dir, "b99999999-deadbeef0000.json")
            )
        )
        self.assertTrue(self._export(manifest))

    def test_sidecar_metadata_is_valid_json(self) -> None:
        self._commit("front", [1], [1])
        for name in os.listdir(self.archive.batches_dir):
            with open(os.path.join(self.archive.batches_dir, name)) as fp:
                json.load(fp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
