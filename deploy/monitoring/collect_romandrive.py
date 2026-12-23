#!/usr/bin/env python3
"""Write bounded RomanDrive quota and private-route health metrics."""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable


OUTPUT = Path("/srv/apps/monitoring/textfile_collector/romandrive.prom")
BROKER_SOCKET = "/run/roman-platform/romandrive-quota/broker.sock"
EXPECTED_UUID = "4b49e434-9887-4cf0-a04c-4e97ed76f998"
EXPECTED_PROJECT_ID = 42042
EXPECTED_HEADROOM_BYTES = 100_000_000_000
APPLICATION_HEALTH_URL = "http://127.0.0.1:18110/status.php"
TRUSTED_DOMAIN_FILE = Path("/etc/roman-platform/romandrive/runtime.env")
UPLOAD_GUARD_SCRIPT = Path("/opt/roman-platform/bin/romandrive-network-guard.py")
TRUSTED_DOMAIN_PATTERN = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def query_broker() -> dict[str, Any]:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    try:
        client.connect(BROKER_SOCKET)
        client.sendall(b'{"op":"status"}\n')
        response = bytearray()
        while len(response) <= 8192 and b"\n" not in response:
            chunk = client.recv(1024)
            if not chunk:
                break
            response.extend(chunk)
    finally:
        client.close()
    if len(response) > 8192 or not response.endswith(b"\n"):
        raise ValueError("incomplete broker status frame")
    payload = json.loads(response.decode("ascii").strip())
    if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(payload.get("status"), dict):
        raise ValueError("invalid broker status response")
    return payload["status"]


def valid_status(status: Any) -> bool:
    if not isinstance(status, dict):
        return False
    if (
        status.get("mount_verified") is not True
        or status.get("filesystem_uuid") != EXPECTED_UUID
        or status.get("filesystem_type") != "ext4"
        or status.get("project_id") != EXPECTED_PROJECT_ID
        or status.get("protected_headroom_bytes") != EXPECTED_HEADROOM_BYTES
        or status.get("project_quota_active") is not True
        or status.get("kernel_limit_matches_effective") is not True
        or not isinstance(status.get("writes_blocked"), bool)
        or not isinstance(status.get("reservation_coverage_verified"), bool)
    ):
        return False
    required = ("filesystem_capacity_bytes", "filesystem_available_bytes", "project_usage_bytes", "configured_quota_bytes")
    if any(isinstance(status.get(key), bool) or not isinstance(status.get(key), int) or status[key] < 0 for key in required):
        return False
    if status["filesystem_available_bytes"] > status["filesystem_capacity_bytes"]:
        return False
    for key in ("effective_quota_bytes", "effective_writable_bytes", "remaining_write_budget_bytes", "maximum_safe_total_quota_bytes"):
        value = status.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            return False
    effective = status.get("effective_quota_bytes")
    return effective is None or effective <= status["configured_quota_bytes"]


def read_trusted_domain(path: Path = TRUSTED_DOMAIN_FILE) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        values = [
            line.partition("=")[2]
            for line in path.read_text(encoding="ascii").splitlines()
            if line.partition("=")[0] == "ROMANDRIVE_TRUSTED_DOMAIN"
        ]
    except (OSError, UnicodeDecodeError):
        return None
    if len(values) != 1 or TRUSTED_DOMAIN_PATTERN.fullmatch(values[0]) is None:
        return None
    return values[0]


def probe_application(
    opener: Callable[..., Any] = urllib.request.urlopen,
    trusted_domain: str | None = None,
) -> bool:
    domain = trusted_domain or read_trusted_domain()
    if not isinstance(domain, str) or TRUSTED_DOMAIN_PATTERN.fullmatch(domain) is None:
        return False
    request = urllib.request.Request(
        APPLICATION_HEALTH_URL,
        headers={
            "Cache-Control": "no-cache",
            "Host": domain,
            "X-Forwarded-For": "127.0.0.1",
            "X-Forwarded-Proto": "https",
        },
    )
    try:
        with opener(request, timeout=3) as response:
            payload = response.read(8192)
            return response.status == 200 and b'"installed":true' in payload
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def probe_upload_guard(
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    script: Path = UPLOAD_GUARD_SCRIPT,
) -> bool:
    try:
        info = script.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) & 0o022
            or script.resolve(strict=True) != script
        ):
            return False
        result = runner(
            ["/usr/bin/python3", "-I", str(script), "--check"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return False


def render_metrics(
    status: dict[str, Any] | None,
    application_up: bool,
    upload_guard_active: bool = False,
) -> str:
    values: dict[str, int] = {
        "romandrive_collector_up": 1,
        "romandrive_application_up": int(application_up),
        "romandrive_upload_bandwidth_guard_active": int(upload_guard_active),
        "romandrive_quota_broker_up": int(status is not None),
        "romandrive_project_quota_active": int(status is not None and status["project_quota_active"] is True),
        "romandrive_mount_verified": int(status is not None and status["mount_verified"] is True),
        "romandrive_writes_blocked": int(status is None or status["writes_blocked"]),
        "romandrive_reservation_coverage_verified": int(status is not None and status["reservation_coverage_verified"]),
        "romandrive_effective_quota_known": int(status is not None and status.get("effective_quota_bytes") is not None),
        "romandrive_write_budget_known": int(status is not None and status.get("remaining_write_budget_bytes") is not None),
    }
    fields = {
        "filesystem_capacity_bytes": "romandrive_filesystem_capacity_bytes",
        "filesystem_available_bytes": "romandrive_filesystem_available_bytes",
        "project_usage_bytes": "romandrive_project_usage_bytes",
        "configured_quota_bytes": "romandrive_configured_quota_bytes",
        "effective_quota_bytes": "romandrive_effective_quota_bytes",
        "effective_writable_bytes": "romandrive_effective_writable_bytes",
        "remaining_write_budget_bytes": "romandrive_remaining_write_budget_bytes",
        "maximum_safe_total_quota_bytes": "romandrive_maximum_safe_total_quota_bytes",
        "non_romandrive_reserved_growth_bytes": "romandrive_reserved_growth_bytes",
        "pending_unallocated_upload_reservations_bytes": "romandrive_pending_upload_reservations_bytes",
        "operational_safety_margin_bytes": "romandrive_operational_safety_margin_bytes",
    }
    if status is not None:
        for source, metric in fields.items():
            value = status.get(source)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                values[metric] = value
    lines = [f"{name} {value}" for name, value in sorted(values.items())]
    lines.append(f"romandrive_metrics_collected_timestamp_seconds {int(time.time())}")
    return "\n".join(lines) + "\n"


def write_metrics(payload: str, output: Path = OUTPUT) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{os.getpid()}.tmp")
    secure_flags = getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | secure_flags, 0o644)
    try:
        with os.fdopen(descriptor, "w", encoding="ascii", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    os.chmod(output, 0o644, follow_symlinks=False)


def collect_metrics(
    broker_reader: Callable[[], dict[str, Any]] = query_broker,
    app_probe: Callable[[], bool] = probe_application,
    upload_guard_probe: Callable[[], bool] = probe_upload_guard,
) -> str:
    try:
        status = broker_reader()
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        status = None
    if status is not None and not valid_status(status):
        status = None
    return render_metrics(status, app_probe(), upload_guard_probe())


def main() -> int:
    write_metrics(collect_metrics())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
