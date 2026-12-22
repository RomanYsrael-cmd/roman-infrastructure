#!/usr/bin/env python3
"""Safely initialize the fixed RomanDrive project directories on the HDD."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable


MOUNT_PATH = Path("/srv/data")
PROJECT_ROOT = Path("/srv/data/romandrive")
FILESYSTEM_UUID = "dd635258-6475-4588-b5c5-5de99eeed185"
PROJECT_ID = 42042
STORAGE_GID = 42045
DIRECTORY_MODE = 0o2770
CHILD_DIRECTORIES = frozenset({"data", "work"})


class StorageProvisionError(RuntimeError):
    """Raised when fixed RomanDrive storage cannot be prepared safely."""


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
    if root == parent or root.parent != parent:
        raise StorageProvisionError("The RomanDrive project path is not the fixed direct child of its mount.")

    changed = False
    root_info = _directory_info(root)
    if root_info is None:
        try:
            root.mkdir(mode=DIRECTORY_MODE)
        except FileExistsError:
            pass
        except OSError as exc:
            raise StorageProvisionError("The RomanDrive project directory could not be created.") from exc
        root_info = _directory_info(root)
        changed = True
    if root_info is None or root_info.st_dev != parent_info.st_dev:
        raise StorageProvisionError("The RomanDrive project directory is not on its registered filesystem.")

    names = _children(root)
    if not names.issubset(CHILD_DIRECTORIES):
        raise StorageProvisionError("The RomanDrive project contains an unapproved directory entry.")
    for name in sorted(CHILD_DIRECTORIES):
        child = root / name
        child_info = _directory_info(child)
        if child_info is None:
            try:
                child.mkdir(mode=DIRECTORY_MODE)
            except FileExistsError:
                pass
            except OSError as exc:
                raise StorageProvisionError("A fixed RomanDrive child directory could not be created.") from exc
            child_info = _directory_info(child)
            changed = True
        if child_info is None or child_info.st_dev != root_info.st_dev:
            raise StorageProvisionError("A RomanDrive child directory is outside the registered filesystem.")

    if _children(root) != CHILD_DIRECTORIES:
        raise StorageProvisionError("The RomanDrive project must contain exactly data and work directories.")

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
    for path in (root, root / "data", root / "work"):
        if _directory_info(path) is None:
            raise StorageProvisionError("A RomanDrive project directory disappeared during initialization.")
        info = read_metadata(path)
        if info.st_uid != 0 or info.st_gid != storage_gid:
            if change_owner is None:
                raise StorageProvisionError("RomanDrive project directory ownership cannot be secured on this platform.")
            try:
                change_owner(path, 0, storage_gid, follow_symlinks=False)
            except OSError as exc:
                raise StorageProvisionError("RomanDrive project directory ownership could not be secured.") from exc
            changed = True
            info = read_metadata(path)
        if stat.S_IMODE(info.st_mode) != DIRECTORY_MODE:
            try:
                change_mode(path, DIRECTORY_MODE, follow_symlinks=False)
            except OSError as exc:
                raise StorageProvisionError("RomanDrive project directory permissions could not be secured.") from exc
            changed = True
        final_info = read_metadata(path)
        if (
            final_info.st_uid != 0
            or final_info.st_gid != storage_gid
            or stat.S_IMODE(final_info.st_mode) != DIRECTORY_MODE
        ):
            raise StorageProvisionError("RomanDrive project directory metadata did not pass final verification.")

    return changed


def _verify_live_mount() -> None:
    try:
        canonical_mount = MOUNT_PATH.resolve(strict=True)
    except OSError as exc:
        raise StorageProvisionError("The RomanDrive HDD mount is unavailable.") from exc
    if canonical_mount != MOUNT_PATH:
        raise StorageProvisionError("The RomanDrive HDD mount path is not canonical.")
    result = subprocess.run(
        ["findmnt", "--json", "--target", str(MOUNT_PATH), "--output", "TARGET,UUID,FSTYPE,OPTIONS"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        raise StorageProvisionError("The RomanDrive HDD mount identity could not be verified.")
    try:
        filesystems = json.loads(result.stdout).get("filesystems", [])
        fs = filesystems[0] if isinstance(filesystems, list) and len(filesystems) == 1 else None
        options = set(str(fs.get("options", "")).split(",")) if isinstance(fs, dict) else set()
    except (json.JSONDecodeError, TypeError):
        fs, options = None, set()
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
    except (StorageProvisionError, OSError, subprocess.SubprocessError):
        print("RomanDrive storage initialization refused safely.", file=sys.stderr)
        return 1
    print("changed" if changed else "verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
