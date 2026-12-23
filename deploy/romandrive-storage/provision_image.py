#!/usr/bin/env python3
"""Create RomanDrive's fixed, fully allocated ext4 backing image safely."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path


OUTER_MOUNT = Path("/srv/data")
OUTER_UUID = "dd635258-6475-4588-b5c5-5de99eeed185"
IMAGE_PATH = Path("/srv/data/romandrive-storage.img")
IMAGE_STAGING_PATH = Path("/srv/data/.romandrive-storage.img.provisioning")
IMAGE_SIZE_BYTES = 510_000_000_000
OUTER_HEADROOM_BYTES = 100_000_000_000
OUTER_SAFETY_MARGIN_BYTES = 20_000_000_000
INNER_UUID = "4b49e434-9887-4cf0-a04c-4e97ed76f998"
IMAGE_MOUNTPOINT = Path("/srv/data/romandrive")


class StorageImageError(RuntimeError):
    """Raised when the fixed storage image cannot be prepared safely."""


def _command(arguments: list[str], *, timeout: int = 30) -> str:
    result = subprocess.run(arguments, check=False, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise StorageImageError("A fixed RomanDrive storage-image check failed.")
    return result.stdout.strip()


def _filesystem_record(path: Path) -> dict[str, object]:
    try:
        output = _command([
            "findmnt", "--json", "--target", str(path),
            "--output", "TARGET,SOURCE,UUID,FSTYPE,OPTIONS",
        ])
        filesystems = json.loads(output).get("filesystems", [])
        if len(filesystems) != 1 or not isinstance(filesystems[0], dict):
            raise StorageImageError("The RomanDrive backing filesystem could not be identified.")
        return filesystems[0]
    except (json.JSONDecodeError, TypeError, KeyError) as exc:
        raise StorageImageError("The RomanDrive backing filesystem could not be identified.") from exc


def _mounted_image_record() -> dict[str, object] | None:
    result = subprocess.run(
        [
            "findmnt", "--json", "--mountpoint", str(IMAGE_MOUNTPOINT),
            "--output", "TARGET,SOURCE,UUID,FSTYPE,OPTIONS",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    try:
        filesystems = json.loads(result.stdout).get("filesystems", [])
        return filesystems[0] if len(filesystems) == 1 and isinstance(filesystems[0], dict) else None
    except (json.JSONDecodeError, TypeError, KeyError):
        raise StorageImageError("The mounted RomanDrive image identity could not be parsed.") from None


def _verify_mounted_image(filesystem: dict[str, object]) -> None:
    options = set(str(filesystem.get("options", "")).split(","))
    source = filesystem.get("source")
    if (
        filesystem.get("target") != str(IMAGE_MOUNTPOINT)
        or filesystem.get("uuid") != INNER_UUID
        or filesystem.get("fstype") != "ext4"
        or not ({"prjquota", "pquota"} & options)
        or not isinstance(source, str)
    ):
        raise StorageImageError("An unapproved filesystem is mounted at the RomanDrive image path.")
    try:
        device = Path(source).resolve(strict=True)
        device_info = device.stat()
        backing_path = Path(
            f"/sys/dev/block/{os.major(device_info.st_rdev)}:{os.minor(device_info.st_rdev)}/loop/backing_file"
        ).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise StorageImageError("The mounted RomanDrive image source could not be verified.") from exc
    if not stat.S_ISBLK(device_info.st_mode) or backing_path != IMAGE_PATH.as_posix():
        raise StorageImageError("The mounted RomanDrive filesystem is not backed by the fixed image.")


def _verify_outer_mount(*, require_capacity: bool) -> None:
    try:
        canonical = OUTER_MOUNT.resolve(strict=True)
        mount_info = OUTER_MOUNT.lstat()
        filesystem = _filesystem_record(OUTER_MOUNT)
        available = os.statvfs(OUTER_MOUNT).f_bavail * os.statvfs(OUTER_MOUNT).f_frsize
    except OSError as exc:
        raise StorageImageError("The RomanDrive backing HDD is unavailable.") from exc
    if (
        canonical != OUTER_MOUNT
        or not stat.S_ISDIR(mount_info.st_mode)
        or filesystem.get("target") != str(OUTER_MOUNT)
        or filesystem.get("uuid") != OUTER_UUID
        or filesystem.get("fstype") != "ext4"
    ):
        raise StorageImageError("The RomanDrive backing HDD identity does not match the fixed policy.")
    if require_capacity and available < IMAGE_SIZE_BYTES + OUTER_HEADROOM_BYTES + OUTER_SAFETY_MARGIN_BYTES:
        raise StorageImageError("The backing HDD lacks space for the preallocated image and protected headroom.")


def _verify_image(path: Path, *, require_final_path: bool) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise StorageImageError("The RomanDrive storage image is unavailable.") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_size != IMAGE_SIZE_BYTES
        or info.st_blocks * 512 < info.st_size
        or (require_final_path and path != IMAGE_PATH)
    ):
        raise StorageImageError("The RomanDrive image is not a fully allocated, fixed-size root-owned file.")
    uuid = _command(["blkid", "-p", "-s", "UUID", "-o", "value", "--", str(path)])
    filesystem_type = _command(["blkid", "-p", "-s", "TYPE", "-o", "value", "--", str(path)])
    if uuid != INNER_UUID or filesystem_type != "ext4":
        raise StorageImageError("The RomanDrive image filesystem identity does not match the fixed policy.")


def ensure_image() -> bool:
    """Create the fixed image once and never replace or remove existing data."""
    _verify_outer_mount(require_capacity=False)
    try:
        parent_info = OUTER_MOUNT.lstat()
        if parent_info.st_uid != 0 or parent_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise StorageImageError("The RomanDrive image parent directory is not safely owned.")
        mounted_image = _mounted_image_record()
        if mounted_image is not None:
            _verify_image(IMAGE_PATH, require_final_path=True)
            _verify_mounted_image(mounted_image)
            return False
        try:
            mountpoint_info = IMAGE_MOUNTPOINT.lstat()
        except FileNotFoundError:
            IMAGE_MOUNTPOINT.mkdir(mode=0o755)
        else:
            if not stat.S_ISDIR(mountpoint_info.st_mode) or mountpoint_info.st_uid != 0:
                raise StorageImageError("The RomanDrive image mount point is not a root-owned directory.")
            with os.scandir(IMAGE_MOUNTPOINT) as entries:
                if next(entries, None) is not None:
                    raise StorageImageError("Existing data at the RomanDrive mount point will not be hidden.")
        if IMAGE_PATH.exists() or IMAGE_PATH.is_symlink():
            _verify_image(IMAGE_PATH, require_final_path=True)
            return False
        if IMAGE_STAGING_PATH.exists() or IMAGE_STAGING_PATH.is_symlink():
            raise StorageImageError("A prior RomanDrive image preparation needs inspection before retry.")
        _verify_outer_mount(require_capacity=True)
        if not hasattr(os, "posix_fallocate"):
            raise StorageImageError("Reliable physical image preallocation is unavailable.")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(IMAGE_STAGING_PATH, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.fchown(fd, 0, 0)
            os.posix_fallocate(fd, 0, IMAGE_SIZE_BYTES)
            os.fsync(fd)
        finally:
            os.close(fd)

        _command([
            "mke2fs", "-q", "-F", "-m", "0", "-t", "ext4", "-O", "project,quota",
            "-U", INNER_UUID, "-L", "RomanDrive", str(IMAGE_STAGING_PATH),
        ], timeout=1800)
        # Some mkfs implementations deallocate zero-filled extents while writing
        # the filesystem. Reallocate every block after formatting so free ext4
        # space is backed by reserved outer-HDD blocks as well.
        image_fd = os.open(
            IMAGE_STAGING_PATH,
            os.O_RDWR | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            os.posix_fallocate(image_fd, 0, IMAGE_SIZE_BYTES)
            os.fsync(image_fd)
        finally:
            os.close(image_fd)
        _verify_image(IMAGE_STAGING_PATH, require_final_path=False)
        # link() provides no-replace publication on the same filesystem.
        os.link(IMAGE_STAGING_PATH, IMAGE_PATH, follow_symlinks=False)
        _verify_image(IMAGE_PATH, require_final_path=True)
        directory_fd = os.open(OUTER_MOUNT, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        os.unlink(IMAGE_STAGING_PATH)
        _verify_outer_mount(require_capacity=False)
        available = os.statvfs(OUTER_MOUNT).f_bavail * os.statvfs(OUTER_MOUNT).f_frsize
        if available < OUTER_HEADROOM_BYTES + OUTER_SAFETY_MARGIN_BYTES:
            raise StorageImageError("The backing HDD headroom check failed after image allocation.")
        return True
    except StorageImageError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise StorageImageError("RomanDrive image preparation refused safely.") from exc


def main() -> int:
    if len(sys.argv) != 1:
        print("This fixed RomanDrive image provisioner accepts no arguments.", file=sys.stderr)
        return 2
    try:
        changed = ensure_image()
    except (StorageImageError, OSError, subprocess.SubprocessError):
        print("RomanDrive image preparation refused safely.", file=sys.stderr)
        return 1
    print("created" if changed else "verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
