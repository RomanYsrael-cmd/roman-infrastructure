#!/usr/bin/env python3
"""Safely initialize the fixed RomanDrive project directories on its ext4 image."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable


OUTER_MOUNT_PATH = Path("/srv/data")
OUTER_FILESYSTEM_UUID = "dd635258-6475-4588-b5c5-5de99eeed185"
MOUNT_PATH = Path("/srv/data/romandrive")
PROJECT_ROOT = Path("/srv/data/romandrive")
FILESYSTEM_UUID = "4b49e434-9887-4cf0-a04c-4e97ed76f998"
PROJECT_ID = 42042
STORAGE_GID = 42045
INITIAL_QUOTA_BYTES = 300_000_000_000
EMPTY_PROJECT_TOLERANCE_BYTES = 16_000_000
QUOTA_STATE_PATH = Path("/var/lib/romandrive-quota/settings.json")
Q_GETQUOTA = 0x800007
Q_SETQUOTA = 0x800008
PRJQUOTA = 2
QIF_BLIMITS = 1
KIB = 1024
DIRECTORY_MODE = 0o2770
LOST_FOUND_MODE = 0o700
CHILD_DIRECTORIES = frozenset({"data", "lost+found", "work"})


class StorageProvisionError(RuntimeError):
    """Raised when fixed RomanDrive storage cannot be prepared safely."""


class Dqblk(ctypes.Structure):
    _fields_ = [
        ("dqb_bhardlimit", ctypes.c_uint64),
        ("dqb_bsoftlimit", ctypes.c_uint64),
        ("dqb_curspace", ctypes.c_uint64),
        ("dqb_ihardlimit", ctypes.c_uint64),
        ("dqb_isoftlimit", ctypes.c_uint64),
        ("dqb_curinodes", ctypes.c_uint64),
        ("dqb_btime", ctypes.c_uint64),
        ("dqb_itime", ctypes.c_uint64),
        ("dqb_valid", ctypes.c_uint32),
    ]


def _directory_info(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise StorageProvisionError("A fixed RomanDrive directory is not a real directory.")
    return info


def _children(path: Path) -> set[str]:
    try:
        with os.scandir(path) as entries:
            return {entry.name for entry in entries}
    except OSError as exc:
        raise StorageProvisionError("A fixed RomanDrive directory could not be inspected.") from exc


def _directory_is_empty(path: Path) -> bool:
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError as exc:
        raise StorageProvisionError("A fixed RomanDrive directory could not be inspected.") from exc


def _read_project_attributes(path: Path) -> tuple[int, str]:
    result = subprocess.run(
        ["lsattr", "-p", "-d", "--", str(path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        raise StorageProvisionError("RomanDrive project quota attributes could not be read.")
    match = re.match(r"^\s*([0-9]+)\s+([A-Za-z-]+)\s+", result.stdout)
    if match is None:
        raise StorageProvisionError("RomanDrive project quota attributes were not recognized.")
    return int(match.group(1)), match.group(2)


def _set_project_attributes(path: Path, project_id: int) -> None:
    result = subprocess.run(
        ["chattr", "-p", str(project_id), "+P", "--", str(path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        raise StorageProvisionError("RomanDrive project quota attributes could not be initialized.")


def _project_quota() -> tuple[int, int]:
    device = Path("/dev/disk/by-uuid") / FILESYSTEM_UUID
    quota = Dqblk()
    libc = ctypes.CDLL(None, use_errno=True)
    function = libc.quotactl
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
    function.restype = ctypes.c_int
    command = (Q_GETQUOTA << 8) | PRJQUOTA
    if function(command, os.fsencode(device), PROJECT_ID, ctypes.byref(quota)) != 0:
        raise StorageProvisionError("RomanDrive project quota state could not be read.")
    return int(quota.dqb_curspace), int(quota.dqb_bhardlimit) * KIB


def _set_project_limit(bytes_limit: int) -> None:
    device = Path("/dev/disk/by-uuid") / FILESYSTEM_UUID
    quota = Dqblk()
    quota.dqb_bhardlimit = (bytes_limit + KIB - 1) // KIB
    quota.dqb_valid = QIF_BLIMITS
    libc = ctypes.CDLL(None, use_errno=True)
    function = libc.quotactl
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
    function.restype = ctypes.c_int
    command = (Q_SETQUOTA << 8) | PRJQUOTA
    if function(command, os.fsencode(device), PROJECT_ID, ctypes.byref(quota)) != 0:
        error = ctypes.get_errno()
        message = "RomanDrive initial project quota could not be applied."
        if error == errno.EPERM:
            message = "RomanDrive project quota initialization lacks the required host capability."
        raise StorageProvisionError(message)


def _ensure_initial_quota() -> bool:
    """Set 300 GB only for a new, empty project with no persisted administrator setting."""
    if QUOTA_STATE_PATH.exists() or QUOTA_STATE_PATH.is_symlink():
        return False
    used, current_limit = _project_quota()
    if current_limit:
        return False
    if used > EMPTY_PROJECT_TOLERANCE_BYTES or any(
        not _directory_is_empty(PROJECT_ROOT / name)
        for name in CHILD_DIRECTORIES
    ):
        raise StorageProvisionError("Non-empty RomanDrive data has no kernel project quota and will not be changed.")
    _set_project_limit(INITIAL_QUOTA_BYTES)
    used_after, limit_after = _project_quota()
    expected = ((INITIAL_QUOTA_BYTES + KIB - 1) // KIB) * KIB
    if used_after != used or limit_after != expected:
        raise StorageProvisionError("The initial RomanDrive project quota failed verification.")
    return True


def ensure_layout(
    root: Path = PROJECT_ROOT,
    *,
    storage_gid: int = STORAGE_GID,
    project_id: int = PROJECT_ID,
    attribute_reader: Callable[[Path], tuple[int, str]] = _read_project_attributes,
    attribute_setter: Callable[[Path, int], None] = _set_project_attributes,
    metadata_reader: Callable[[Path], Any] | None = None,
    metadata_chown: Callable[..., None] | None = None,
    metadata_chmod: Callable[..., None] | None = None,
) -> bool:
    """Create the fixed directory layout without removing or recursively changing data."""
    root = Path(root)
    parent = root.parent
    parent_info = _directory_info(parent)
    if parent_info is None or parent.resolve(strict=True) != parent:
        raise StorageProvisionError("The RomanDrive storage mount path is unavailable or non-canonical.")
    if root != PROJECT_ROOT or root.parent != parent:
        raise StorageProvisionError("The RomanDrive project path is not the fixed storage mount root.")

    changed = False
    root_info = _directory_info(root)
    if root_info is None:
        raise StorageProvisionError("The RomanDrive storage image is not mounted at its fixed path.")
    if root_info.st_dev == parent_info.st_dev:
        raise StorageProvisionError("The RomanDrive project root is not on its dedicated filesystem image.")

    names = _children(root)
    if not names.issubset(CHILD_DIRECTORIES):
        raise StorageProvisionError("The RomanDrive project contains an unapproved directory entry.")
    for name in sorted(CHILD_DIRECTORIES):
        child_mode = LOST_FOUND_MODE if name == "lost+found" else DIRECTORY_MODE
        child = root / name
        child_info = _directory_info(child)
        if child_info is None:
            try:
                child.mkdir(mode=child_mode)
            except FileExistsError:
                pass
            except OSError as exc:
                raise StorageProvisionError("A fixed RomanDrive child directory could not be created.") from exc
            child_info = _directory_info(child)
            changed = True
        if child_info is None or child_info.st_dev != root_info.st_dev:
            raise StorageProvisionError("A RomanDrive child directory is outside the registered filesystem.")

    if _children(root) != CHILD_DIRECTORIES:
        raise StorageProvisionError("The RomanDrive project must contain only data, work, and lost+found.")

    # Existing data is accepted only when the kernel project identity is already
    # correct. A broken or partial project is never repaired by silently claiming
    # files that may have been written before project inheritance was enabled.
    for name in sorted(CHILD_DIRECTORIES):
        child = root / name
        current_id, flags = attribute_reader(child)
        if current_id != project_id or "P" not in flags:
            if not _directory_is_empty(child):
                raise StorageProvisionError("A non-empty RomanDrive directory lacks its project quota identity.")
            attribute_setter(child, project_id)
            current_id, flags = attribute_reader(child)
            if current_id != project_id or "P" not in flags:
                raise StorageProvisionError("A RomanDrive child directory failed project quota verification.")
            changed = True

    current_id, flags = attribute_reader(root)
    if current_id != project_id or "P" not in flags:
        attribute_setter(root, project_id)
        current_id, flags = attribute_reader(root)
        if current_id != project_id or "P" not in flags:
            raise StorageProvisionError("The RomanDrive project root failed quota verification.")
        changed = True

    read_metadata = metadata_reader or (lambda path: path.lstat())
    change_owner = metadata_chown or getattr(os, "chown", None)
    change_mode = metadata_chmod or os.chmod
    metadata_policy = (
        (root, storage_gid, DIRECTORY_MODE),
        (root / "data", storage_gid, DIRECTORY_MODE),
        (root / "work", storage_gid, DIRECTORY_MODE),
        (root / "lost+found", 0, LOST_FOUND_MODE),
    )
    for path, expected_gid, expected_mode in metadata_policy:
        if _directory_info(path) is None:
            raise StorageProvisionError("A RomanDrive project directory disappeared during initialization.")
        info = read_metadata(path)
        if info.st_uid != 0 or info.st_gid != expected_gid:
            if change_owner is None:
                raise StorageProvisionError("RomanDrive project directory ownership cannot be secured on this platform.")
            try:
                change_owner(path, 0, expected_gid, follow_symlinks=False)
            except OSError as exc:
                raise StorageProvisionError("RomanDrive project directory ownership could not be secured.") from exc
            changed = True
            info = read_metadata(path)
        if stat.S_IMODE(info.st_mode) != expected_mode:
            try:
                change_mode(path, expected_mode, follow_symlinks=False)
            except OSError as exc:
                raise StorageProvisionError("RomanDrive project directory permissions could not be secured.") from exc
            changed = True
        final_info = read_metadata(path)
        if (
            final_info.st_uid != 0
            or final_info.st_gid != expected_gid
            or stat.S_IMODE(final_info.st_mode) != expected_mode
        ):
            raise StorageProvisionError("RomanDrive project directory metadata did not pass final verification.")

    return changed


def _verify_live_mount() -> None:
    try:
        canonical_mount = MOUNT_PATH.resolve(strict=True)
        canonical_outer = OUTER_MOUNT_PATH.resolve(strict=True)
    except OSError as exc:
        raise StorageProvisionError("The RomanDrive backing HDD or storage image mount is unavailable.") from exc
    if canonical_mount != MOUNT_PATH or canonical_outer != OUTER_MOUNT_PATH:
        raise StorageProvisionError("A RomanDrive storage mount path is not canonical.")

    def record(path: Path) -> tuple[dict[str, Any] | None, set[str]]:
        result = subprocess.run(
            ["findmnt", "--json", "--target", str(path), "--output", "TARGET,UUID,FSTYPE,OPTIONS"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return None, set()
        try:
            filesystems = json.loads(result.stdout).get("filesystems", [])
            fs = filesystems[0] if isinstance(filesystems, list) and len(filesystems) == 1 else None
            options = set(str(fs.get("options", "")).split(",")) if isinstance(fs, dict) else set()
            return fs if isinstance(fs, dict) else None, options
        except (json.JSONDecodeError, TypeError):
            return None, set()

    fs, options = record(MOUNT_PATH)
    outer_fs, _ = record(OUTER_MOUNT_PATH)
    if (
        not isinstance(outer_fs, dict)
        or outer_fs.get("target") != str(OUTER_MOUNT_PATH)
        or outer_fs.get("uuid") != OUTER_FILESYSTEM_UUID
        or outer_fs.get("fstype") != "ext4"
    ):
        raise StorageProvisionError("The RomanDrive backing HDD identity does not match the fixed policy.")
    if (
        not isinstance(fs, dict)
        or fs.get("target") != str(MOUNT_PATH)
        or fs.get("uuid") != FILESYSTEM_UUID
        or fs.get("fstype") != "ext4"
        or not ({"prjquota", "pquota"} & options)
    ):
        raise StorageProvisionError("RomanDrive storage requires the registered ext4 UUID with project quotas active.")


def main() -> int:
    if len(sys.argv) != 1:
        print("This fixed RomanDrive provisioner accepts no arguments.", file=sys.stderr)
        return 2
    try:
        _verify_live_mount()
        changed = ensure_layout()
        changed = _ensure_initial_quota() or changed
    except (StorageProvisionError, OSError, subprocess.SubprocessError):
        print("RomanDrive storage initialization refused safely.", file=sys.stderr)
        return 1
    print("changed" if changed else "verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
