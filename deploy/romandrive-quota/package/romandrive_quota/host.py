"""Linux-only ext4/project-quota adapter.

All host paths and the project ID are constants. Requests cannot select a
filesystem, file path, project ID, executable, mount, or container operation.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import json
import os
import secrets
import stat
import struct
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterator

from .model import (
    INITIAL_QUOTA_BYTES,
    MAX_CONFIGURED_BYTES,
    PROTECTED_HEADROOM_BYTES,
    CapacityError,
    CapacityInputs,
    calculate_capacity,
    physical_hard_limit_bytes,
    validate_requested_quota,
)
from .protocol import parse_request

EXPECTED_UUID = "dd635258-6475-4588-b5c5-5de99eeed185"
MOUNT_PATH = Path("/srv/data")
PROJECT_ROOT = Path("/srv/data/romandrive")
PROJECT_ID = 42042
CONFIG_PATH = Path("/etc/roman-platform/romandrive/quota.json")
STATE_DIR = Path("/var/lib/romandrive-quota")
STATE_PATH = STATE_DIR / "settings.json"
STATE_LOCK_PATH = STATE_DIR / "operation.lock"
STATE_OWNER_UID = 0
STATE_DIR_MODE = 0o750
STATE_LOCK_MODE = 0o600
APP_UID = 33  # pinned official Nextcloud Apache image www-data identity
SOCKET_GROUP_GID = 42042
MAX_REQUEST_BYTES = 512
EXT4_SUPER_MAGIC = 0xEF53
FS_IOC_FSGETXATTR = 0x801C581F
FS_XFLAG_PROJINHERIT = 0x00000200
Q_GETQUOTA = 0x800007
Q_SETQUOTA = 0x800008
PRJQUOTA = 2
QIF_BLIMITS = 1
KIB = 1024


class BrokerError(RuntimeError):
    """Safe operational failure; details must not include secrets."""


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


@contextmanager
def _exclusive_state_lock() -> Iterator[None]:
    """Serialize broker and timer mutations across their separate processes."""
    directory_fd: int | None = None
    lock_fd: int | None = None
    try:
        STATE_DIR.mkdir(mode=STATE_DIR_MODE, parents=True, exist_ok=True)
        directory_fd = os.open(
            STATE_DIR,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
        directory_info = os.fstat(directory_fd)
        if (
            not stat.S_ISDIR(directory_info.st_mode)
            or directory_info.st_uid != STATE_OWNER_UID
            or stat.S_IMODE(directory_info.st_mode) != STATE_DIR_MODE
        ):
            raise BrokerError("quota state directory ownership or mode is unsafe")
        lock_fd = os.open(
            STATE_LOCK_PATH.name,
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
            STATE_LOCK_MODE,
            dir_fd=directory_fd,
        )
        lock_info = os.fstat(lock_fd)
        if (
            not stat.S_ISREG(lock_info.st_mode)
            or lock_info.st_uid != STATE_OWNER_UID
            or stat.S_IMODE(lock_info.st_mode) != STATE_LOCK_MODE
        ):
            raise BrokerError("quota operation lock ownership or mode is unsafe")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
    except OSError as exc:
        if lock_fd is not None:
            os.close(lock_fd)
        if directory_fd is not None:
            os.close(directory_fd)
        raise BrokerError("quota operation lock is unavailable") from exc
    except BaseException:
        if lock_fd is not None:
            os.close(lock_fd)
        if directory_fd is not None:
            os.close(directory_fd)
        raise

    try:
        yield
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
            os.close(directory_fd)


def _mount_record() -> tuple[str, set[str]]:
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines()
    except OSError as exc:
        raise BrokerError("mount information is unavailable") from exc
    for line in lines:
        before, separator, after = line.partition(" - ")
        if not separator:
            continue
        left = before.split()
        right = after.split()
        if len(left) < 6 or len(right) < 3:
            continue
        mountpoint = left[4].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
        if mountpoint == str(MOUNT_PATH):
            return right[0], set(left[5].split(",")) | set(right[2].split(","))
    raise BrokerError("expected filesystem mount is missing")


def _verify_mount_and_project() -> None:
    filesystem_type, options = _mount_record()
    if filesystem_type != "ext4" or not ({"prjquota", "pquota"} & options):
        raise BrokerError("ext4 project quota is not mounted and active")
    try:
        mount_stat = os.stat(MOUNT_PATH, follow_symlinks=False)
        project_real = PROJECT_ROOT.resolve(strict=True)
        project_stat = os.stat(PROJECT_ROOT, follow_symlinks=False)
        device_link = Path("/dev/disk/by-uuid") / EXPECTED_UUID
        block_stat = os.stat(device_link, follow_symlinks=True)
    except OSError as exc:
        raise BrokerError("filesystem identity or project root is unavailable") from exc
    if project_real != PROJECT_ROOT or not stat.S_ISDIR(project_stat.st_mode):
        raise BrokerError("project root is not canonical")
    if os.major(block_stat.st_rdev) != os.major(mount_stat.st_dev) or os.minor(block_stat.st_rdev) != os.minor(mount_stat.st_dev):
        raise BrokerError("filesystem UUID does not match the mounted project filesystem")
    if project_stat.st_dev != mount_stat.st_dev or project_stat.st_uid != 0:
        raise BrokerError("project root ownership or filesystem differs from policy")
    try:
        fd = os.open(PROJECT_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            buffer = bytearray(28)
            fcntl.ioctl(fd, FS_IOC_FSGETXATTR, buffer, True)
        finally:
            os.close(fd)
        xflags, _, _, project_id, _ = struct.unpack("=5I", buffer[:20])
    except OSError as exc:
        raise BrokerError("project ID/inheritance could not be verified") from exc
    if project_id != PROJECT_ID or not (xflags & FS_XFLAG_PROJINHERIT):
        raise BrokerError("project root ID or inheritance flag does not match policy")


def _call_quotactl(operation: int, dqblk: Dqblk) -> None:
    command = (operation << 8) | PRJQUOTA
    libc = ctypes.CDLL(None, use_errno=True)
    function = libc.quotactl
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
    function.restype = ctypes.c_int
    device = Path("/dev/disk/by-uuid") / EXPECTED_UUID
    result = function(command, os.fsencode(device), PROJECT_ID, ctypes.byref(dqblk))
    if result != 0:
        error = ctypes.get_errno()
        safe = {
            errno.EINVAL: "project quota state is unavailable",
            errno.ENODEV: "project filesystem is unavailable",
            errno.EPERM: "quota broker lacks its required capability",
            errno.EDQUOT: "project quota is exhausted",
        }.get(error, "kernel quota operation failed")
        raise BrokerError(safe)


def _project_quota() -> tuple[int, int]:
    dqblk = Dqblk()
    _call_quotactl(Q_GETQUOTA, dqblk)
    return int(dqblk.dqb_curspace), int(dqblk.dqb_bhardlimit) * KIB


def _set_project_hard_limit(bytes_limit: int) -> None:
    if isinstance(bytes_limit, bool) or not isinstance(bytes_limit, int) or not 0 <= bytes_limit <= MAX_CONFIGURED_BYTES:
        raise BrokerError("quota request is outside the fixed byte ceiling")
    blocks = max(1, (bytes_limit + KIB - 1) // KIB)
    dqblk = Dqblk()
    dqblk.dqb_bhardlimit = blocks
    dqblk.dqb_bsoftlimit = 0
    dqblk.dqb_valid = QIF_BLIMITS
    _call_quotactl(Q_SETQUOTA, dqblk)


def _read_config() -> dict[str, Any]:
    try:
        info = CONFIG_PATH.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
            raise BrokerError("quota policy file ownership or mode is unsafe")
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except BrokerError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise BrokerError("quota policy file is unavailable or invalid") from exc
    required = {
        "schema_version",
        "filesystem_uuid",
        "project_root",
        "project_id",
        "protected_headroom_bytes",
        "non_romandrive_reserved_growth_bytes",
        "pending_unallocated_upload_reservations_bytes",
        "operational_safety_margin_bytes",
        "reservation_coverage_verified",
    }
    if not isinstance(raw, dict) or set(raw) != required:
        raise BrokerError("quota policy schema is invalid")
    if (
        isinstance(raw["schema_version"], bool)
        or raw["schema_version"] != 1
        or raw["filesystem_uuid"] != EXPECTED_UUID
        or raw["project_root"] != str(PROJECT_ROOT)
        or isinstance(raw["project_id"], bool)
        or raw["project_id"] != PROJECT_ID
        or raw["protected_headroom_bytes"] != PROTECTED_HEADROOM_BYTES
        or not isinstance(raw["reservation_coverage_verified"], bool)
    ):
        raise BrokerError("quota policy identity or protected floor does not match compiled policy")
    for key in (
        "non_romandrive_reserved_growth_bytes",
        "pending_unallocated_upload_reservations_bytes",
        "operational_safety_margin_bytes",
    ):
        value = raw[key]
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise BrokerError("quota reservation input is invalid")
    return raw


def _read_state() -> tuple[int, list[dict[str, Any]]]:
    try:
        info = STATE_PATH.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
            raise BrokerError("quota state ownership or mode is unsafe")
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return INITIAL_QUOTA_BYTES, []
    except BrokerError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise BrokerError("quota state is unavailable or invalid") from exc
    if not isinstance(state, dict) or set(state) != {"configured_quota_bytes", "history"}:
        raise BrokerError("quota state schema is invalid")
    value = state["configured_quota_bytes"]
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_CONFIGURED_BYTES:
        raise BrokerError("quota state byte count is invalid")
    history = state["history"]
    if not isinstance(history, list) or len(history) > 200:
        raise BrokerError("quota audit history is invalid")
    for event in history:
        if (
            not isinstance(event, dict)
            or set(event) != {"time_unix", "actor_uid", "previous_configured_bytes", "requested_configured_bytes", "physical_hard_limit_bytes"}
            or any(isinstance(event[key], bool) or not isinstance(event[key], int) or event[key] < 0 for key in event)
            or event["actor_uid"] != APP_UID
        ):
            raise BrokerError("quota audit history is invalid")
    return value, history


def _atomic_state_write(configured_bytes: int, history: list[dict[str, Any]]) -> None:
    STATE_DIR.mkdir(mode=0o750, parents=True, exist_ok=True)
    if STATE_DIR.is_symlink() or os.stat(STATE_DIR, follow_symlinks=False).st_uid != 0:
        raise BrokerError("quota state directory is not root-owned")
    temporary = STATE_DIR / f".settings.{secrets.token_hex(12)}.tmp"
    payload = json.dumps({"configured_quota_bytes": configured_bytes, "history": history[-200:]}, sort_keys=True) + "\n"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        encoded = memoryview(payload.encode("ascii"))
        while encoded:
            written = os.write(fd, encoded)
            if written <= 0:
                raise BrokerError("quota state write did not complete")
            encoded = encoded[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, STATE_PATH)
    directory_fd = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


class QuotaService:
    """One-operation-at-a-time root broker backend."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def status(self) -> dict[str, Any]:
        with self._lock, _exclusive_state_lock():
            return self._status()

    def reconcile_lower_limit(self) -> dict[str, Any]:
        """Lower an unsafe limit from the root-only periodic guard path."""
        with self._lock, _exclusive_state_lock():
            current = self._status()
            if current["kernel_hard_limit_bytes"] > current["expected_kernel_hard_limit_bytes"]:
                _set_project_hard_limit(int(current["expected_kernel_hard_limit_bytes"]))
                return self._status()
            return current

    def _status(self) -> dict[str, Any]:
        _verify_mount_and_project()
        config = _read_config()
        used, hard_limit = _project_quota()
        configured, history = _read_state()

        def snapshot() -> tuple[Any, Any, int, int]:
            fs = os.statvfs(PROJECT_ROOT)
            available_bytes = int(fs.f_bavail) * int(fs.f_frsize)
            result_value = calculate_capacity(CapacityInputs(
                filesystem_available_bytes=available_bytes,
                current_project_usage_bytes=used,
                configured_quota_bytes=configured,
                protected_headroom_bytes=int(config["protected_headroom_bytes"]),
                non_romandrive_reserved_growth_bytes=config["non_romandrive_reserved_growth_bytes"],
                pending_unallocated_upload_reservations_bytes=config["pending_unallocated_upload_reservations_bytes"],
                operational_safety_margin_bytes=config["operational_safety_margin_bytes"],
                reservation_coverage_verified=config["reservation_coverage_verified"],
            ))
            return fs, result_value, available_bytes, physical_hard_limit_bytes(used, result_value.effective_quota_bytes)

        fs, result, available, expected_limit = snapshot()
        limit_matches = hard_limit == expected_limit
        writes_blocked = result.writes_blocked or not limit_matches
        return {
            "mount_verified": True,
            "filesystem_uuid": EXPECTED_UUID,
            "filesystem_type": "ext4",
            "project_id": PROJECT_ID,
            "project_quota_active": True,
            "kernel_limit_matches_effective": limit_matches,
            "filesystem_capacity_bytes": int(fs.f_blocks) * int(fs.f_frsize),
            "filesystem_available_bytes": available,
            "project_usage_bytes": used,
            "kernel_hard_limit_bytes": hard_limit,
            "expected_kernel_hard_limit_bytes": expected_limit,
            "configured_quota_bytes": configured,
            "reservation_coverage_verified": bool(config["reservation_coverage_verified"]),
            "protected_headroom_bytes": int(config["protected_headroom_bytes"]),
            "non_romandrive_reserved_growth_bytes": config["non_romandrive_reserved_growth_bytes"],
            "pending_unallocated_upload_reservations_bytes": config["pending_unallocated_upload_reservations_bytes"],
            "operational_safety_margin_bytes": config["operational_safety_margin_bytes"],
            "remaining_write_budget_bytes": result.remaining_write_budget_bytes,
            "maximum_safe_total_quota_bytes": result.maximum_safe_total_quota_bytes,
            "effective_quota_bytes": result.effective_quota_bytes,
            "effective_writable_bytes": result.effective_writable_bytes,
            "writes_blocked": writes_blocked,
            "history": history,
        }

    def set_configured_quota(self, requested: int) -> dict[str, Any]:
        with self._lock, _exclusive_state_lock():
            return self._set_configured_quota(requested)

    def _set_configured_quota(self, requested: int) -> dict[str, Any]:
        current = self._status()
        if (
            requested == current["configured_quota_bytes"]
            and current["kernel_limit_matches_effective"] is True
        ):
            return current
        verified = current["reservation_coverage_verified"]
        validated = validate_requested_quota(
            requested,
            current_configured_bytes=current["configured_quota_bytes"],
            current_project_usage_bytes=current["project_usage_bytes"],
            maximum_safe_total_quota_bytes=current["maximum_safe_total_quota_bytes"],
            reservation_coverage_verified=verified,
        )
        previous = int(current["configured_quota_bytes"])
        used = int(current["project_usage_bytes"])
        safe_total = current["maximum_safe_total_quota_bytes"]
        effective = None if safe_total is None else min(validated, int(safe_total))
        physical_limit = physical_hard_limit_bytes(used, effective)
        prior_kernel_limit = int(current["kernel_hard_limit_bytes"])
        history = list(current["history"])
        history.append({
            "time_unix": int(time.time()),
            "actor_uid": APP_UID,
            "previous_configured_bytes": previous,
            "requested_configured_bytes": validated,
            "physical_hard_limit_bytes": physical_limit,
        })

        # Persist increases before loosening the kernel boundary. For a
        # reduction, tighten the kernel first so a crash cannot leave a larger
        # write window. Any half-transaction is surfaced as a limit mismatch;
        # status then blocks writes until an administrator retries/reconciles.
        if physical_limit > prior_kernel_limit:
            _atomic_state_write(validated, history)
            try:
                _set_project_hard_limit(physical_limit)
            except Exception:
                try:
                    _atomic_state_write(previous, list(current["history"]))
                finally:
                    raise
        else:
            _set_project_hard_limit(physical_limit)
            try:
                _atomic_state_write(validated, history)
            except Exception:
                raise
        return self._status()
