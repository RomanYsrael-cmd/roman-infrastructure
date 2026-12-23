from __future__ import annotations

import hashlib
import importlib.util
import stat
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "deploy" / "romandrive-storage" / "provision.py"
SPEC = importlib.util.spec_from_file_location("romandrive_storage_provision", MODULE_PATH)
provision = importlib.util.module_from_spec(SPEC)
assert SPEC is not None and SPEC.loader is not None
SPEC.loader.exec_module(provision)


class RomanDriveStorageProvisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="romandrive-storage-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "romandrive"
        self.projects: set[Path] = set()
        self.metadata: dict[Path, tuple[int, int, int]] = {}

    def _read_project(self, path: Path) -> tuple[int, str]:
        if path in self.projects:
            return 42042, "------------P--"
        return 0, "----------------"

    def _set_project(self, path: Path, project_id: int) -> None:
        self.assertEqual(project_id, 42042)
        self.projects.add(path)

    def _read_metadata(self, path: Path):
        actual = path.lstat()
        uid, gid, mode = self.metadata.get(
            path,
            (actual.st_uid, actual.st_gid, actual.st_mode),
        )
        return SimpleNamespace(st_dev=actual.st_dev, st_uid=uid, st_gid=gid, st_mode=mode)

    def _chown(self, path: Path, uid: int, gid: int, **_kwargs) -> None:
        actual = self._read_metadata(path)
        self.metadata[path] = (uid, gid, actual.st_mode)

    def _chmod(self, path: Path, mode: int, **_kwargs) -> None:
        actual = self._read_metadata(path)
        self.metadata[path] = (actual.st_uid, actual.st_gid, stat.S_IFDIR | mode)

    def _ensure(self) -> bool:
        return provision.ensure_layout(
            self.root,
            attribute_reader=self._read_project,
            attribute_setter=self._set_project,
            metadata_reader=self._read_metadata,
            metadata_chown=self._chown,
            metadata_chmod=self._chmod,
        )

    def test_initializes_fixed_directories_and_is_idempotent(self):
        self.assertTrue(self._ensure())
        self.assertEqual({path.name for path in self.root.iterdir()}, {"data", "work"})
        self.assertEqual(self.projects, {self.root, self.root / "data", self.root / "work"})
        self.assertEqual(self.metadata[self.root][:2], (0, 42045))
        self.assertEqual(stat.S_IMODE(self.metadata[self.root][2]), 0o2770)
        self.assertFalse(self._ensure())

    def test_refuses_unexpected_project_entries_without_deleting_them(self):
        self.root.mkdir()
        marker = self.root / "unreviewed-entry"
        marker.write_text("preserve", encoding="utf-8")
        with self.assertRaisesRegex(provision.StorageProvisionError, "unapproved directory entry"):
            self._ensure()
        self.assertEqual(marker.read_text(encoding="utf-8"), "preserve")

    def test_refuses_nonempty_unprojected_data_without_changing_it(self):
        (self.root / "data").mkdir(parents=True)
        (self.root / "work").mkdir()
        marker = self.root / "data" / "existing.bin"
        marker.write_bytes(b"existing data")
        with self.assertRaisesRegex(provision.StorageProvisionError, "non-empty RomanDrive directory"):
            self._ensure()
        self.assertEqual(marker.read_bytes(), b"existing data")

    def test_checksum_manifest_matches_the_fixed_helper(self):
        digest, relative_path = (ROOT / "deploy" / "romandrive-storage" / "SHA256SUMS").read_text(encoding="ascii").strip().split("  ", 1)
        self.assertEqual(relative_path, "provision.py")
        self.assertEqual(digest, hashlib.sha256(MODULE_PATH.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
