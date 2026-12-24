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

EXPECTED_UUID = "4b49e434-9887-4cf0-a04c-4e97ed76f998"
OUTER_FILESYSTEM_UUID = "dd635258-6475-4588-b5c5-5de99eeed185"
OUTER_MOUNT_PATH = Path("/srv/data")
IMAGE_PATH = Path("/srv/data/romandrive-storage.img")
IMAGE_SIZE_BYTES = 510_000_000_000
# Keep ten decimal GB of the fixed image outside RomanDrive's project quota
# for ext4 metadata and filesystem-level variance. The remaining ceiling is
# below the verified free block count of this image and also bounds quota
# increases if outer HDD free space rises after unrelated files are removed.
PROJECT_VOLUME_CAPACITY_BYTES = IMAGE_SIZE_BYTES - 10_000_000_000
MOUNT_PATH = Path("/srv/data/romandrive")
PROJECT_ROOT = Path("/srv/data/romandrive")
PROJECT_ID = 42042
CONFIG_PATH = Path("/etc/roman-platform/romandrive/quota.json")
STATE_DIR = Path("/var/lib/romandrive-quota")
STATE_PATH = STATE_DIR / "settings.json"
RESERVATIONS_PATH = STATE_DIR / "write-reservations.json"
STATE_LOCK_PATH = STATE_DIR / "operation.lock"
STATE_OWNER_UID = 0
STATE_DIR_MODE = 0o750
STATE_LOCK_MODE = 0o600
APP_UID = 33  # RomanDrive pins Nextcloud FPM www-data to this non-root identity
SOCKET_GROUP_GID = 42042
MAX_REQUEST_BYTES = 512
MAX_WRITE_RESERVATION_STATE_RECORDS = 4096
INITIAL_UNKNOWN_WRITE_RESERVATION_BYTES = 8 * 1024 * 1024
WRITE_RESERVATION_TTL_SECONDS = 2 * 60 * 60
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
    _verify_backing_image(mount_stat)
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


def _verify_backing_image(mount_stat: os.stat_result) -> None:
    """Ensure the project filesystem is the fixed, fully allocated image on the HDD."""
    try:
        outer_block = os.stat(Path("/dev/disk/by-uuid") / OUTER_FILESYSTEM_UUID, follow_symlinks=True)
        outer_stat = os.stat(OUTER_MOUNT_PATH, follow_symlinks=False)
        image_stat = IMAGE_PATH.lstat()
        sysfs_backing = Path(
            f"/sys/dev/block/{os.major(mount_stat.st_dev)}:{os.minor(mount_stat.st_dev)}/loop/backing_file"
        )
        backing_path = Path(sysfs_backing.read_text(encoding="utf-8").strip())
    except OSError as exc:
        raise BrokerError("the fixed RomanDrive backing image could not be verified") from exc
    if (
        os.major(outer_block.st_rdev) != os.major(outer_stat.st_dev)
        or os.minor(outer_block.st_rdev) != os.minor(outer_stat.st_dev)
        or backing_path != IMAGE_PATH
        or not stat.S_ISREG(image_stat.st_mode)
        or image_stat.st_uid != 0
        or stat.S_IMODE(image_stat.st_mode) != 0o600
        or image_stat.st_size != IMAGE_SIZE_BYTES
        or image_stat.st_blocks * 512 < image_stat.st_size
    ):
        raise BrokerError("the RomanDrive image is not fully allocated on its registered HDD")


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


def _read_write_reservations() -> list[dict[str, Any]]:
    """Read and reap the fixed-scope, root-owned write admission leases."""
    try:
        info = RESERVATIONS_PATH.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != STATE_OWNER_UID or stat.S_IMODE(info.st_mode) != 0o600:
            raise BrokerError("write reservation state ownership or mode is unsafe")
        raw = json.loads(RESERVATIONS_PATH.read_text(encoding="ascii"))
    except FileNotFoundError:
        return []
    except BrokerError:
        raise
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BrokerError("write reservation state is unavailable or invalid") from exc
    if not isinstance(raw, list) or len(raw) > MAX_WRITE_RESERVATION_STATE_RECORDS:
        raise BrokerError("write reservation state schema is invalid")
    now = int(time.time())
    active: list[dict[str, Any]] = []
    migrated = False
    for item in raw:
        if (
            not isinstance(item, dict)
            or set(item) not in (
                {"lease_id", "reserved_bytes", "expires_at_unix"},
                {"lease_id", "reserved_bytes", "expires_at_unix", "consumed_bytes"},
            )
            or not isinstance(item["lease_id"], str)
            or len(item["lease_id"]) != 32
            or any(char not in "0123456789abcdef" for char in item["lease_id"])
            or isinstance(item["reserved_bytes"], bool)
            or not isinstance(item["reserved_bytes"], int)
            or not 0 <= item["reserved_bytes"] <= MAX_CONFIGURED_BYTES
            or isinstance(item["expires_at_unix"], bool)
            or not isinstance(item["expires_at_unix"], int)
            or item["expires_at_unix"] <= 0
            or isinstance(item.get("consumed_bytes", 0), bool)
            or not isinstance(item.get("consumed_bytes", 0), int)
            or not 0 <= item.get("consumed_bytes", 0) <= MAX_CONFIGURED_BYTES
        ):
            raise BrokerError("write reservation state schema is invalid")
        if item["expires_at_unix"] > now:
            if "consumed_bytes" not in item:
                item = {**item, "consumed_bytes": 0}
                migrated = True
            active.append(item)
    if len(active) > MAX_WRITE_RESERVATION_STATE_RECORDS:
        raise BrokerError("write reservation state contains too many active leases")
    if len(active) != len(raw) or migrated:
        _atomic_reservations_write(active)
    return active


def _atomic_reservations_write(reservations: list[dict[str, Any]]) -> None:
    """Persist active write reservations without following a symlink."""
    if len(reservations) > MAX_WRITE_RESERVATION_STATE_RECORDS:
        raise BrokerError("too many active write reservations")
    STATE_DIR.mkdir(mode=STATE_DIR_MODE, parents=True, exist_ok=True)
    directory_info = os.stat(STATE_DIR, follow_symlinks=False)
    if not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != STATE_OWNER_UID or stat.S_IMODE(directory_info.st_mode) != STATE_DIR_MODE:
        raise BrokerError("quota state directory ownership or mode is unsafe")
    temporary = STATE_DIR / f".write-reservations.{secrets.token_hex(12)}.tmp"
    payload = json.dumps(reservations, sort_keys=True, separators=(",", ":")) + "\n"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        encoded = memoryview(payload.encode("ascii"))
        while encoded:
            written = os.write(fd, encoded)
            if written <= 0:
                raise BrokerError("write reservation state write did not complete")
            encoded = encoded[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, RESERVATIONS_PATH)
    directory_fd = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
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

    def reserve_write(self, requested_bytes: int | None) -> dict[str, Any]:
        """Atomically reserve known bytes or an initial chunk for a stream."""
        return self._reserve_write(requested_bytes, reserve_all=False)

    def reserve_all_write(self) -> dict[str, Any]:
        """Preserve the old client's full-capacity reservation during rollback."""
        return self._reserve_write(None, reserve_all=True)

    def _reserve_write(self, requested_bytes: int | None, *, reserve_all: bool) -> dict[str, Any]:
        with self._lock, _exclusive_state_lock():
            current = self._status()
            if current["writes_blocked"] or current["kernel_limit_matches_effective"] is not True:
                raise BrokerError("RomanDrive writes are suspended by storage safeguards")
            reservations = _read_write_reservations()
            if len(reservations) >= MAX_WRITE_RESERVATION_STATE_RECORDS:
                raise BrokerError("the bounded RomanDrive reservation ledger is full")
            available = current["unreserved_write_capacity_bytes"]
            if isinstance(available, bool) or not isinstance(available, int) or available <= 0:
                raise BrokerError("no safe RomanDrive write capacity is available")
            if reserve_all:
                amount = available
            elif requested_bytes is None:
                amount = min(available, INITIAL_UNKNOWN_WRITE_RESERVATION_BYTES)
            else:
                amount = requested_bytes
            if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0 or amount > available:
                raise BrokerError("write exceeds the current safe admission budget")
            lease_id = secrets.token_hex(16)
            reservations.append({
                "lease_id": lease_id,
                "reserved_bytes": amount,
                "consumed_bytes": 0,
                "expires_at_unix": int(time.time()) + WRITE_RESERVATION_TTL_SECONDS,
            })
            _atomic_reservations_write(reservations)
            status = self._status()
            return {"lease_id": lease_id, "reserved_bytes": amount, "consumed_bytes": 0, "status": status}

    def grow_write(self, lease_id: str, additional_bytes: int) -> dict[str, Any]:
        """Atomically add capacity to a live stream reservation."""
        if (
            not isinstance(lease_id, str)
            or len(lease_id) != 32
            or any(char not in "0123456789abcdef" for char in lease_id)
            or isinstance(additional_bytes, bool)
            or not isinstance(additional_bytes, int)
            or not 1 <= additional_bytes <= MAX_CONFIGURED_BYTES
        ):
            raise BrokerError("write reservation growth request is invalid")
        with self._lock, _exclusive_state_lock():
            current = self._status()
            if current["writes_blocked"] or current["kernel_limit_matches_effective"] is not True:
                raise BrokerError("RomanDrive writes are suspended by storage safeguards")
            reservations = _read_write_reservations()
            lease = next((item for item in reservations if item["lease_id"] == lease_id), None)
            if lease is None:
                raise BrokerError("write reservation is no longer active")
            available = current["unreserved_write_capacity_bytes"]
            if isinstance(available, bool) or not isinstance(available, int) or additional_bytes > available:
                raise BrokerError("write growth exceeds the current safe admission budget")
            total = int(lease["reserved_bytes"]) + additional_bytes
            if total > MAX_CONFIGURED_BYTES:
                raise BrokerError("write reservation exceeds the fixed broker ceiling")
            lease["reserved_bytes"] = total
            lease["expires_at_unix"] = int(time.time()) + WRITE_RESERVATION_TTL_SECONDS
            _atomic_reservations_write(reservations)
            return {
                "lease_id": lease_id,
                "reserved_bytes": total,
                "consumed_bytes": int(lease["consumed_bytes"]),
                "lease_renewed": True,
            }

    def consume_write(self, lease_id: str, consumed_bytes: int) -> dict[str, Any]:
        """Idempotently release already-written bytes from a live reservation."""
        if (
            not isinstance(lease_id, str)
            or len(lease_id) != 32
            or any(char not in "0123456789abcdef" for char in lease_id)
            or isinstance(consumed_bytes, bool)
            or not isinstance(consumed_bytes, int)
            or not 1 <= consumed_bytes <= MAX_CONFIGURED_BYTES
        ):
            raise BrokerError("consumed write byte count is invalid")
        with self._lock, _exclusive_state_lock():
            _verify_mount_and_project()
            reservations = _read_write_reservations()
            lease = next((item for item in reservations if item["lease_id"] == lease_id), None)
            if lease is None:
                raise BrokerError("write reservation is no longer active")
            prior_consumed = int(lease["consumed_bytes"])
            if consumed_bytes > prior_consumed:
                delta = consumed_bytes - prior_consumed
                if delta > int(lease["reserved_bytes"]):
                    raise BrokerError("written bytes exceed the active reservation")
                lease["reserved_bytes"] = int(lease["reserved_bytes"]) - delta
                lease["consumed_bytes"] = consumed_bytes
                lease["expires_at_unix"] = int(time.time()) + WRITE_RESERVATION_TTL_SECONDS
                _atomic_reservations_write(reservations)
            return {
                "lease_id": lease_id,
                "reserved_bytes": int(lease["reserved_bytes"]),
                "consumed_bytes": int(lease["consumed_bytes"]),
            }

    def release_write(self, lease_id: str) -> dict[str, Any]:
        """Release only a broker-issued opaque lease; duplicate release is safe."""
        with self._lock, _exclusive_state_lock():
            reservations = _read_write_reservations()
            remaining = [item for item in reservations if item["lease_id"] != lease_id]
            if len(remaining) != len(reservations):
                _atomic_reservations_write(remaining)
            return self._status()

    def renew_write(self, lease_id: str) -> dict[str, Any]:
        """Extend a live lease so long transfers remain reserved while active."""
        with self._lock, _exclusive_state_lock():
            _verify_mount_and_project()
            reservations = _read_write_reservations()
            for item in reservations:
                if item["lease_id"] == lease_id:
                    expires_at = int(time.time()) + WRITE_RESERVATION_TTL_SECONDS
                    item["expires_at_unix"] = expires_at
                    _atomic_reservations_write(reservations)
                    return {"lease_renewed": True, "expires_at_unix": expires_at}
            raise BrokerError("write reservation is no longer active")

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
        active_reservations = _read_write_reservations()
        active_reserved_bytes = sum(int(item["reserved_bytes"]) for item in active_reservations)
        configured_pending = config["pending_unallocated_upload_reservations_bytes"]
        combined_pending = None if configured_pending is None else int(configured_pending) + active_reserved_bytes

        outer_fs = os.statvfs(OUTER_MOUNT_PATH)
        outer_available = int(outer_fs.f_bavail) * int(outer_fs.f_frsize)

        def snapshot() -> tuple[int, Any, int, int]:
            # ext4 statvfs on a project-quota root is capped by that project's
            # current hard limit. Feeding it back into capacity calculation
            # makes the safety guard repeatedly shrink the quota to current
            # usage. Use the verified backing HDD free space for the protected
            # reserve, and separately cap the total by this fixed image's
            # conservative project-data capacity.
            result_value = calculate_capacity(CapacityInputs(
                filesystem_available_bytes=outer_available,
                current_project_usage_bytes=used,
                configured_quota_bytes=configured,
                project_volume_capacity_bytes=PROJECT_VOLUME_CAPACITY_BYTES,
                protected_headroom_bytes=int(config["protected_headroom_bytes"]),
                non_romandrive_reserved_growth_bytes=config["non_romandrive_reserved_growth_bytes"],
                pending_unallocated_upload_reservations_bytes=combined_pending,
                operational_safety_margin_bytes=config["operational_safety_margin_bytes"],
                reservation_coverage_verified=config["reservation_coverage_verified"],
            ))
            safe_physical_total = (
                used
                if result_value.maximum_safe_total_quota_bytes is None
                else result_value.maximum_safe_total_quota_bytes
            )
            physical_ceiling = min(configured, safe_physical_total)
            safe_volume_available = max(0, PROJECT_VOLUME_CAPACITY_BYTES - used)
            return safe_volume_available, result_value, physical_hard_limit_bytes(used, physical_ceiling), physical_ceiling

        safe_volume_available, result, expected_limit, safe_physical_total = snapshot()
        if result.inputs_verified and result.remaining_write_budget_bytes is not None:
            unreserved_write_capacity = max(0, min(
                configured - used - active_reserved_bytes,
                int(result.remaining_write_budget_bytes),
                PROJECT_VOLUME_CAPACITY_BYTES - used - active_reserved_bytes,
            ))
        else:
            unreserved_write_capacity = None
        image_info = IMAGE_PATH.lstat()
        limit_matches = hard_limit == expected_limit
        writes_blocked = result.writes_blocked or not limit_matches
        return {
            "mount_verified": True,
            "filesystem_uuid": EXPECTED_UUID,
            "filesystem_type": "ext4",
            "project_id": PROJECT_ID,
            "project_quota_active": True,
            "kernel_limit_matches_effective": limit_matches,
            "filesystem_capacity_bytes": PROJECT_VOLUME_CAPACITY_BYTES,
            "filesystem_available_bytes": safe_volume_available,
            "outer_filesystem_capacity_bytes": int(outer_fs.f_blocks) * int(outer_fs.f_frsize),
            "outer_filesystem_available_bytes": outer_available,
            "backing_image_bytes": int(image_info.st_size),
            "backing_image_allocated_bytes": int(image_info.st_blocks) * 512,
            "outer_headroom_ok": outer_available >= PROTECTED_HEADROOM_BYTES,
            "project_usage_bytes": used,
            "kernel_hard_limit_bytes": hard_limit,
            "expected_kernel_hard_limit_bytes": expected_limit,
            "configured_quota_bytes": configured,
            "reservation_coverage_verified": bool(config["reservation_coverage_verified"]),
            "active_upload_reservations_bytes": active_reserved_bytes,
            "active_upload_reservation_count": len(active_reservations),
            "configured_pending_unallocated_upload_reservations_bytes": configured_pending,
            "protected_headroom_bytes": int(config["protected_headroom_bytes"]),
            "non_romandrive_reserved_growth_bytes": config["non_romandrive_reserved_growth_bytes"],
            "pending_unallocated_upload_reservations_bytes": combined_pending,
            "operational_safety_margin_bytes": config["operational_safety_margin_bytes"],
            "remaining_write_budget_bytes": result.remaining_write_budget_bytes,
            "maximum_safe_total_quota_bytes": result.maximum_safe_total_quota_bytes,
            "maximum_safe_kernel_quota_bytes": safe_physical_total,
            "effective_quota_bytes": result.effective_quota_bytes,
            "effective_writable_bytes": result.effective_writable_bytes,
            "unreserved_write_capacity_bytes": unreserved_write_capacity,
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
        physical_limit = physical_hard_limit_bytes(
            used,
            min(validated, int(current["maximum_safe_kernel_quota_bytes"])),
        )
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
