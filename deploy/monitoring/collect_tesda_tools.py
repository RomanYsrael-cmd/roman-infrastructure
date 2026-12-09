#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


CONFIG = Path("/etc/roman-platform/applications.json")
MONITORING_ENV = Path("/etc/roman-platform/tesda-tools/monitoring.env")
APP_ID = "tesda-tools"
OUTPUT = Path("/srv/apps/monitoring/textfile_collector/tesda_tools.prom")
CONTAINER_RE = re.compile(r"roman-platform-tesda-tools-(backend|worker)-(blue|green)-[a-f0-9]{12}")


def read_env_file(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip().strip("\"'")
    return result


def read_state(path: str) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def probe(address: str, port: int, path: str, expected: bytes, token: str | None = None) -> tuple[int, float, bytes]:
    request = urllib.request.Request(f"http://{address}:{port}{path}")
    if token:
        request.add_header("X-Tesda-Metrics-Token", token)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = response.read(4 * 1024 * 1024 + 1)
            if len(payload) > 4 * 1024 * 1024:
                return 0, time.monotonic() - started, b""
            return int(response.status == 200 and expected in payload), time.monotonic() - started, payload
    except (OSError, urllib.error.URLError, TimeoutError):
        return 0, time.monotonic() - started, b""


def inspect_container(name: str) -> tuple[int, int, float, int, int, int, int, float]:
    if not CONTAINER_RE.fullmatch(name):
        return 0, 0, 0.0, 0, 0, 0, 0, 0.0
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}|{{.State.Health.Status}}|{{.RestartCount}}|{{.HostConfig.Memory}}|{{.HostConfig.PidsLimit}}|{{.HostConfig.NanoCpus}}", name],
        check=False, capture_output=True, text=True, timeout=10,
    )
    if result.returncode != 0:
        return 0, 0, 0.0, 0, 0, 0, 0, 0.0
    fields = result.stdout.strip().split("|")
    if len(fields) != 6:
        return 0, 0, 0.0, 0, 0, 0, 0, 0.0
    running, health, restarts, memory_limit_raw, pids_limit_raw, cpu_limit_raw = fields
    try:
        restart_count = int(restarts)
    except ValueError:
        restart_count = 0
    try:
        memory_limit = max(0, int(memory_limit_raw))
        pids_limit = max(0, int(pids_limit_raw))
        cpu_limit = max(0.0, int(cpu_limit_raw) / 1_000_000_000)
    except ValueError:
        memory_limit = pids_limit = 0
        cpu_limit = 0.0
    health_ok = int(running.lower() == "true" and health.lower() == "healthy")
    stats = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}};{{.MemUsage}};{{.PIDs}}", name],
        check=False, capture_output=True, text=True, timeout=15,
    )
    cpu = memory = pids = 0
    if stats.returncode == 0:
        fields = stats.stdout.strip().split(";")
        try:
            cpu = float(fields[0].strip().rstrip("%"))
            used_text, _limit_text = fields[1].split("/", 1)
            memory = parse_size(used_text.strip())
            pids = int(fields[2].strip())
        except (IndexError, ValueError):
            pass
    return health_ok, restart_count, cpu, memory, memory_limit, pids, pids_limit, cpu_limit


def parse_size(value: str) -> int:
    match = re.fullmatch(r"([0-9.]+)\s*([KMGT]?i?B)", value, re.IGNORECASE)
    if not match:
        return 0
    factor = {"b": 1, "kb": 1000, "kib": 1024, "mb": 1000**2, "mib": 1024**2,
              "gb": 1000**3, "gib": 1024**3, "tb": 1000**4, "tib": 1024**4}
    return int(float(match.group(1)) * factor[match.group(2).lower()])


def parse_application_metrics(payload: bytes) -> list[str]:
    lines = []
    for line in payload.decode("utf-8", errors="replace").splitlines():
        if line.startswith("tesda_tools_") and "\x00" not in line:
            lines.append(line)
    return lines


def write_metrics(lines: list[str]) -> None:
    OUTPUT.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".tesda-tools-", dir=OUTPUT.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write("\n".join(lines) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, OUTPUT)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main() -> int:
    if not os.path.ismount("/srv/apps") or not CONFIG.is_file() or not MONITORING_ENV.is_file():
        return 1
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    app = config.get("applications", {}).get(APP_ID, {})
    state = read_state(app.get("state_file", ""))
    active = state.get("active") if isinstance(state, dict) else None
    components = active.get("components", {}) if isinstance(active, dict) else {}
    token = read_env_file(MONITORING_ENV).get("METRICS_TOKEN", "")
    web_up = worker_up = database_up = storage_up = metrics_up = 0
    probe_seconds = {"web": 0.0, "worker": 0.0}
    containers: dict[str, tuple[str, tuple[int, int, float, int, int, int, int, float]]] = {}
    app_lines: list[str] = []
    for name, registry_name in (("web", "backend"), ("worker", "worker")):
        component = app.get("components", {}).get(registry_name, {})
        record = components.get(registry_name, {}) if isinstance(components, dict) else {}
        slot = record.get("slot") if isinstance(record, dict) else None
        container = record.get("container") if isinstance(record, dict) else None
        if slot not in {"blue", "green"} or not isinstance(container, str):
            continue
        address = component.get("slot_ips", {}).get(slot)
        port = component.get("container_port")
        health_path = component.get("health_path")
        expected = b"worker-ok" if name == "worker" else b'"status":"ok"'
        up, probe_seconds[name], _ = probe(address, port, health_path, expected)
        container_metrics = inspect_container(container)
        health, restarts, cpu, memory, memory_limit, pids, pids_limit, cpu_limit = container_metrics
        up *= health
        if name == "web":
            web_up = up
            metrics_up, _, metrics_payload = probe(address, port, "/internal/metrics", b"tesda_tools_database_up 1", token)
            database_up = int(metrics_up == 1 and b"tesda_tools_database_up 1" in metrics_payload)
            storage_up = int(metrics_up == 1 and b"tesda_tools_r2_up 1" in metrics_payload)
            if metrics_up:
                app_lines = parse_application_metrics(metrics_payload)
        else:
            worker_up = up
        containers[name] = (container, container_metrics)

    lines = [
        'tesda_tools_component_up{app_component="web"} ' + str(web_up),
        'tesda_tools_component_up{app_component="worker"} ' + str(worker_up),
        "tesda_tools_database_up " + str(database_up),
        "tesda_tools_r2_up " + str(storage_up),
        "tesda_tools_metrics_up " + str(metrics_up),
        f'tesda_tools_probe_seconds{{app_component="web"}} {probe_seconds["web"]:.6f}',
        f'tesda_tools_probe_seconds{{app_component="worker"}} {probe_seconds["worker"]:.6f}',
    ]
    lines.extend(app_lines)
    for name, (container, metrics) in containers.items():
        health, restarts, cpu, memory, memory_limit, pids, pids_limit, cpu_limit = metrics
        lines.extend([
            f'tesda_tools_container_health{{app_component="{name}"}} {health}',
            f'tesda_tools_container_restart_count{{app_component="{name}"}} {restarts}',
            f'tesda_tools_container_cpu_percent{{app_component="{name}"}} {cpu:.3f}',
            f'tesda_tools_container_memory_bytes{{app_component="{name}"}} {memory}',
            f'tesda_tools_container_memory_limit_bytes{{app_component="{name}"}} {memory_limit}',
            f'tesda_tools_container_pids{{app_component="{name}"}} {pids}',
            f'tesda_tools_container_pids_limit{{app_component="{name}"}} {pids_limit}',
            f'tesda_tools_container_cpu_limit_cores{{app_component="{name}"}} {cpu_limit:.3f}',
        ])
    write_metrics(lines)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit(1)
