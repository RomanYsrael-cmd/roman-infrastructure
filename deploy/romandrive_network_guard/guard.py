#!/usr/bin/env python3
"""Apply or verify RomanDrive's fixed upload bandwidth guard.

The helper has no Docker socket access. The controller creates the app bridge
with a fixed Linux bridge name and pins the FPM container to a fixed MAC. The
helper resolves that MAC through the Linux bridge forwarding table and shapes
only the matching host-side veth.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable


EXPECTED_BRIDGE = "br-romandrive"
EXPECTED_MAC = "02:42:ac:1e:4c:03"
IFACE_NAME = re.compile(r"^veth[a-zA-Z0-9_.-]{1,11}$")
MAC_ADDRESS = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$")
RATE_BYTES_PER_SECOND = 4_000_000
BURST_BYTES = 65_536
LIMIT_BYTES = 524_288
QDISC_HANDLE = "1:"
BRIDGE_TOOL = "/usr/sbin/bridge"
TC_TOOL = "/usr/sbin/tc"
SYS_CLASS_NET = Path("/sys/class/net")


class GuardError(RuntimeError):
    """The fixed RomanDrive network identity or kernel state is not safe."""


def _run(
    argv: list[str],
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    if not argv or argv[0] not in {TC_TOOL, BRIDGE_TOOL}:
        raise GuardError("A network command was outside the fixed executable allowlist.")
    try:
        result = runner(
            argv,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuardError("A required host network inspection command failed to start.") from exc
    if result.returncode != 0:
        raise GuardError("A required host network inspection command failed.")
    return result.stdout


def _json_list(payload: str, description: str) -> list[dict[str, Any]]:
    try:
        value = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise GuardError(f"The {description} response was not valid JSON.") from exc
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise GuardError(f"The {description} response had an unsupported shape.")
    return value


def _host_veth(
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sys_class_net: Path = SYS_CLASS_NET,
) -> str | None:
    if (
        not isinstance(EXPECTED_BRIDGE, str)
        or re.fullmatch(r"br-[a-z0-9-]{1,12}", EXPECTED_BRIDGE) is None
        or not isinstance(EXPECTED_MAC, str)
        or MAC_ADDRESS.fullmatch(EXPECTED_MAC) is None
    ):
        raise GuardError("The fixed RomanDrive bridge or MAC identity is invalid.")
    bridge_path = sys_class_net / EXPECTED_BRIDGE
    if not bridge_path.exists():
        return None
    if not bridge_path.is_dir() or not (bridge_path / "bridge").is_dir():
        raise GuardError("The fixed RomanDrive Linux bridge is unavailable or mismatched.")
    links = _json_list(_run([BRIDGE_TOOL, "-j", "link", "show"], runner), "Linux bridge link")
    bridge_ports = {
        item.get("ifname")
        for item in links
        if item.get("master") == EXPECTED_BRIDGE and isinstance(item.get("ifname"), str)
    }
    fdb = _json_list(
        _run([BRIDGE_TOOL, "-j", "fdb", "show", "br", EXPECTED_BRIDGE], runner),
        "Linux bridge forwarding table",
    )
    matches = {
        item.get("ifname")
        for item in fdb
        if isinstance(item.get("mac"), str)
        and item["mac"].lower() == EXPECTED_MAC
        and isinstance(item.get("ifname"), str)
    }
    if not matches:
        return None
    if len(matches) != 1:
        raise GuardError("The RomanDrive FPM MAC mapped to more than one host interface.")
    interface = next(iter(matches))
    if (
        not isinstance(interface, str)
        or IFACE_NAME.fullmatch(interface) is None
        or interface not in bridge_ports
        or not (sys_class_net / interface).is_dir()
    ):
        raise GuardError("The RomanDrive FPM host veth failed bridge membership validation.")
    return interface


def _root_qdisc(output: str) -> dict[str, Any]:
    entries = _json_list(output, "traffic-control qdisc")
    root_entries = [
        item for item in entries
        if item.get("root") is True or item.get("parent") in (None, "root")
    ]
    if len(root_entries) != 1:
        raise GuardError("The RomanDrive FPM interface does not have one verifiable root qdisc.")
    return root_entries[0]


def _number(value: Any, *, rate: bool) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return None
    if not rate and "/" in value:
        amount, denominator = value.rsplit("/", 1)
        if denominator != "1":
            return None
        value = amount
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z/]+)?\s*", value)
    if match is None:
        return None
    magnitude = float(match.group(1))
    unit = (match.group(2) or "").lower()
    if rate:
        factors = {"": 1, "bit": 1, "kbit": 1000, "mbit": 1_000_000, "gbit": 1_000_000_000}
        factor = factors.get(unit)
        return int(magnitude * factor / 8) if factor is not None else None
    factors = {"": 1, "b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3, "k": 1024, "m": 1024**2, "g": 1024**3}
    factor = factors.get(unit)
    return int(magnitude * factor) if factor is not None else None


def _is_expected_tbf(qdisc: dict[str, Any]) -> bool:
    options = qdisc.get("options") if isinstance(qdisc.get("options"), dict) else {}
    rate = _number(options.get("rate"), rate=True)
    burst = _number(options.get("burst"), rate=False)
    limit = _number(options.get("limit"), rate=False)
    latency_us = options.get("lat")
    if limit is None and isinstance(latency_us, int) and not isinstance(latency_us, bool) and rate is not None and burst is not None:
        limit = burst + (rate * latency_us + 999_999) // 1_000_000
    return (
        qdisc.get("kind") == "tbf"
        and qdisc.get("handle") == QDISC_HANDLE
        and rate == RATE_BYTES_PER_SECOND
        and burst == BURST_BYTES
        and limit == LIMIT_BYTES
    )


def _verified_active(
    interface: str,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> bool:
    qdisc = _root_qdisc(_run([TC_TOOL, "-j", "-d", "qdisc", "show", "dev", interface], runner))
    return _is_expected_tbf(qdisc)


def apply_guard(
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sys_class_net: Path = SYS_CLASS_NET,
) -> bool:
    interface = _host_veth(runner, sys_class_net)
    if interface is None:
        return False
    current = _root_qdisc(_run([TC_TOOL, "-j", "-d", "qdisc", "show", "dev", interface], runner))
    if _is_expected_tbf(current):
        return True
    if current.get("kind") != "noqueue" or current.get("handle") != "0:":
        raise GuardError("The RomanDrive FPM veth already has an unapproved root qdisc.")
    _run([
        TC_TOOL, "qdisc", "replace", "dev", interface, "root", "handle", QDISC_HANDLE,
        "tbf", "rate", "32mbit", "burst", "64kb", "limit", "512kb",
    ], runner)
    if not _verified_active(interface, runner):
        raise GuardError("The RomanDrive upload bandwidth qdisc did not match its approved settings.")
    return True


def check_guard(
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sys_class_net: Path = SYS_CLASS_NET,
) -> bool:
    interface = _host_veth(runner, sys_class_net)
    return interface is not None and _verified_active(interface, runner)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--check"]:
        try:
            return 0 if check_guard() else 1
        except GuardError:
            return 1
    if args:
        return 2
    try:
        active = apply_guard()
    except GuardError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if active:
        print("RomanDrive upload bandwidth guard active.")
    else:
        print("RomanDrive FPM is not running; no upload guard is required yet.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
