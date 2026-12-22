#!/usr/bin/env python3
"""Root-owned, fixed-scope RomanDrive encrypted backup adapter.

Production commands accept only an operation and, for release snapshots, a
validated source revision. All storage paths, containers, credentials, and the
Restic binary are fixed below. The configuration file is owner-managed and is
deliberately absent until an independent off-host destination is approved.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # The scheduled production command is Linux-only.
    fcntl = None


COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SNAPSHOT_RE = re.compile(r"^[0-9a-f]{8,64}$")
REMOTE_BACKENDS = {"s3", "b2", "azure", "gs", "rest"}
ALLOWED_CREDENTIAL_KEYS = {
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION",
    "RESTIC_REST_USERNAME", "RESTIC_REST_PASSWORD", "B2_ACCOUNT_ID",
    "B2_ACCOUNT_KEY", "AZURE_ACCOUNT_NAME", "AZURE_ACCOUNT_KEY",
}
DOCKER = Path("/usr/bin/docker")
SYSTEMCTL = Path("/usr/bin/systemctl")
FINDMNT = Path("/usr/bin/findmnt")
EXPECTED_UUID = "dd635258-6475-4588-b5c5-5de99eeed185"
EXPECTED_DB_CONTAINER = "roman-platform-romandrive-postgres"
APP_PREFIX = "roman-platform-romandrive-"
WEB_PREFIX = "roman-platform-romandrive-web-"
CRON_TIMER = "roman-platform-romandrive-cron.timer"
CRON_SERVICE = "roman-platform-romandrive-cron.service"


class BackupError(RuntimeError):
    """A safe-to-report backup failure without underlying secret-bearing text."""


@dataclass(frozen=True)
class Paths:
    config: Path = Path("/etc/roman-platform/romandrive/backup.json")
    credentials: Path = Path("/etc/roman-platform/romandrive/backup-credentials.json")
    password: Path = Path("/etc/roman-platform/romandrive/restic-password")
    restic: Path = Path("/usr/local/libexec/roman-platform/romandrive-restic")
    data: Path = Path("/srv/data/romandrive")
    config_root: Path = Path("/srv/apps/romandrive/config")
    state: Path = Path("/srv/apps/romandrive/state/romandrive.json")
    work: Path = Path("/var/lib/roman-platform/romandrive-backup")
    app_lock: Path = Path("/run/lock/roman-platform/romandrive.lock")


Runner = Callable[..., subprocess.CompletedProcess[Any]]


def _safe_json_bytes(payload: bytes, description: str) -> Any:
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError(f"The {description} is invalid.") from exc


def _repository_is_remote(repository: str) -> bool:
    if not isinstance(repository, str) or not repository or len(repository) > 2048:
        return False
    if any(ord(character) < 32 or character.isspace() for character in repository):
        return False
    backend, separator, location = repository.partition(":")
    if not separator or backend not in REMOTE_BACKENDS or not location:
        return False
    if backend == "rest":
        parsed = urlsplit(location)
        return parsed.scheme == "https" and _public_remote_host(parsed.hostname) and parsed.username is None and parsed.password is None
    if backend == "s3" and location.startswith("https://"):
        parsed = urlsplit(location)
        return _public_remote_host(parsed.hostname) and parsed.username is None and parsed.password is None
    # Native object-store backends resolve through their respective remote APIs.
    # Local paths, file:, rclone, and plaintext REST endpoints are not accepted.
    return not location.startswith(("/", "./", "../"))


def _public_remote_host(hostname: str | None) -> bool:
    if not isinstance(hostname, str) or not hostname or hostname.lower().endswith((".local", ".localhost", ".internal")):
        return False
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return hostname.lower() not in {"localhost", "localhost.localdomain"}
    return address.is_global


class BackupAdapter:
    def __init__(
        self,
        paths: Paths = Paths(),
        *,
        runner: Runner = subprocess.run,
        require_root: bool = True,
        verify_mount: bool = True,
        allow_local_repository_for_test: bool = False,
    ) -> None:
        self.paths = paths
        self.runner = runner
        self.require_root = require_root
        self.verify_mount = verify_mount
        self.allow_local_repository_for_test = allow_local_repository_for_test

    def _secure_regular(
        self,
        path: Path,
        *,
        minimum_bytes: int = 0,
        expected_mode: int | None = 0o600,
        executable: bool = False,
    ) -> os.stat_result:
        try:
            info = path.lstat()
        except OSError as exc:
            raise BackupError("A required RomanDrive backup input is unavailable.") from exc
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise BackupError("A required RomanDrive backup input is not a regular file.")
        if self.require_root:
            mode = stat.S_IMODE(info.st_mode)
            unsafe_mode = mode != expected_mode if expected_mode is not None else bool(mode & 0o022)
            if info.st_uid != 0 or unsafe_mode or executable and not mode & 0o111:
                raise BackupError("A RomanDrive backup configuration, executable, or secret has unsafe ownership or permissions.")
        if info.st_size < minimum_bytes:
            raise BackupError("A required RomanDrive backup secret is empty or too short.")
        return info

    def _load_configuration(self) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
        self._secure_regular(self.paths.config, minimum_bytes=2)
        self._secure_regular(self.paths.credentials, minimum_bytes=2)
        self._secure_regular(self.paths.password, minimum_bytes=16)
        self._secure_regular(self.paths.restic, minimum_bytes=1, expected_mode=None, executable=True)
        config = _safe_json_bytes(self.paths.config.read_bytes(), "RomanDrive backup configuration")
        credentials = _safe_json_bytes(self.paths.credentials.read_bytes(), "RomanDrive backup credential file")
        if not isinstance(config, dict) or set(config) != {"version", "repository", "off_host", "retention_days", "transfer_limit_kib"}:
            raise BackupError("The RomanDrive backup configuration has an unsupported shape.")
        transfer_limit = config.get("transfer_limit_kib")
        if (
            config.get("version") != 1
            or config.get("off_host") is not True
            or config.get("retention_days") != 30
            or not isinstance(transfer_limit, int)
            or isinstance(transfer_limit, bool)
            or not 512 <= transfer_limit <= 3900
        ):
            raise BackupError("The RomanDrive backup destination or retention policy is not approved.")
        repository = config.get("repository")
        if not isinstance(repository, str) or not (
            _repository_is_remote(repository)
            or self.allow_local_repository_for_test and (repository.startswith("file:") or Path(repository).is_absolute())
        ):
            raise BackupError("The RomanDrive repository must be an approved encrypted remote destination.")
        if not isinstance(credentials, dict) or set(credentials) - ALLOWED_CREDENTIAL_KEYS:
            raise BackupError("The RomanDrive backup credential file contains unsupported settings.")
        clean_credentials: dict[str, str] = {}
        for key, value in credentials.items():
            if not isinstance(value, str) or not value or any(character in value for character in "\x00\r\n"):
                raise BackupError("The RomanDrive backup credential file has invalid values.")
            clean_credentials[key] = value
        env = {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "LANG": "C.UTF-8",
            "RESTIC_REPOSITORY": repository,
            "RESTIC_PASSWORD_FILE": str(self.paths.password),
            "RESTIC_READ_CONCURRENCY": "1",
            **clean_credentials,
        }
        self.transfer_limit_kib = transfer_limit
        return config, clean_credentials, env

    def _run(
        self,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout: int = 120,
        stdout: Any = subprocess.PIPE,
    ) -> subprocess.CompletedProcess[Any]:
        if not argv or argv[0] not in {str(self.paths.restic), str(DOCKER), str(SYSTEMCTL), str(FINDMNT)}:
            raise BackupError("A command was outside the fixed RomanDrive backup allowlist.")
        executable = argv[0]
        if executable == str(DOCKER) and (len(argv) < 2 or argv[1] not in {"inspect", "exec", "stop", "start"}):
            raise BackupError("A Docker operation was outside the fixed RomanDrive backup allowlist.")
        if executable == str(SYSTEMCTL):
            safe_state_query = len(argv) == 4 and argv[1:3] == ["is-active", "--quiet"] and argv[3] in {CRON_TIMER, CRON_SERVICE}
            safe_timer_change = len(argv) == 3 and argv[1] in {"start", "stop"} and argv[2] == CRON_TIMER
            if not (safe_state_query or safe_timer_change):
                raise BackupError("A systemd operation was outside the fixed RomanDrive backup allowlist.")
        if executable == str(self.paths.restic):
            index = 1
            while index < len(argv) and argv[index] == "--no-cache":
                index += 1
            for flag in ("--limit-upload", "--limit-download"):
                if index < len(argv) and argv[index] == flag and index + 1 < len(argv) and argv[index + 1].isdigit():
                    index += 2
            if index >= len(argv) or argv[index] not in {"snapshots", "backup", "cat", "forget", "check"}:
                raise BackupError("A Restic operation was outside the fixed RomanDrive backup allowlist.")
        try:
            command_env = env if env is not None else {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
            return self.runner(
                argv,
                check=False,
                stdout=stdout,
                stderr=subprocess.PIPE,
                env=command_env,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise BackupError("A required RomanDrive backup command failed to start.") from exc

    def _verify_mount(self) -> None:
        if not self.verify_mount:
            return
        result = self._run(
            [str(FINDMNT), "--noheadings", "--raw", "--output", "UUID,FSTYPE,OPTIONS", "--target", str(self.paths.data)],
            timeout=10,
            stdout=subprocess.PIPE,
        )
        parts = result.stdout.decode("utf-8", "replace").strip().split() if isinstance(result.stdout, bytes) else str(result.stdout).strip().split()
        options = set(parts[2].split(",")) if len(parts) == 3 else set()
        if result.returncode != 0 or len(parts) != 3 or parts[0] != EXPECTED_UUID or parts[1] != "ext4" or not options.intersection({"prjquota", "pquota"}):
            raise BackupError("The RomanDrive data filesystem identity or project-quota mount is unsafe.")

    def _verify_sources(self) -> None:
        for path in (self.paths.data, self.paths.data / "data", self.paths.data / "work", self.paths.config_root):
            try:
                info = path.lstat()
            except OSError as exc:
                raise BackupError("A fixed RomanDrive backup source is unavailable.") from exc
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise BackupError("A fixed RomanDrive backup source is not a canonical directory.")

    def _restic(self, arguments: list[str], env: dict[str, str], *, timeout: int = 300) -> bytes:
        result = self._run(
            [
                str(self.paths.restic), "--no-cache",
                "--limit-upload", str(getattr(self, "transfer_limit_kib", 3900)),
                "--limit-download", str(getattr(self, "transfer_limit_kib", 3900)),
                *arguments,
            ],
            env=env,
            timeout=timeout,
        )
        if result.returncode != 0 or not isinstance(result.stdout, bytes):
            raise BackupError("The encrypted RomanDrive backup repository operation failed.")
        return result.stdout

    def preflight(self) -> dict[str, Any]:
        config, _, env = self._load_configuration()
        self._verify_mount()
        output = self._restic(["snapshots", "--json", "--tag", "romandrive"], env, timeout=45)
        snapshots = _safe_json_bytes(output, "Restic repository response")
        if not isinstance(snapshots, list) or any(not isinstance(item, dict) for item in snapshots):
            raise BackupError("The encrypted RomanDrive repository returned an unsupported response.")
        return {
            "ok": True,
            "off_host": config["off_host"],
            "encrypted": True,
            "repository_available": True,
            "snapshot_count": sum(1 for item in snapshots if "romandrive" in item.get("tags", [])),
        }

    def _docker(self, arguments: list[str], *, timeout: int = 60, stdout: Any = subprocess.PIPE) -> subprocess.CompletedProcess[Any]:
        return self._run([str(DOCKER), *arguments], timeout=timeout, stdout=stdout)

    def _database_dump(self, destination: Path) -> None:
        command = [
            "exec", "--user", "70:42044", EXPECTED_DB_CONTAINER,
            "sh", "-ec",
            "PGPASSWORD=\"$(cat /run/secrets/romandrive_backup_db_password)\" exec pg_dump --host=127.0.0.1 --username=romandrive_backup --dbname=romandrive --format=custom --no-owner --no-acl",
        ]
        try:
            with destination.open("xb") as output:
                os.chmod(destination, 0o600)
                result = self._docker(command, timeout=1800, stdout=output)
        except OSError as exc:
            raise BackupError("The fixed RomanDrive database dump could not be created.") from exc
        if result.returncode != 0:
            raise BackupError("The fixed RomanDrive database dump failed.")
        try:
            with destination.open("rb") as dump:
                if destination.stat().st_size < 5 or dump.read(5) != b"PGDMP":
                    raise BackupError("The RomanDrive database dump did not pass its format check.")
        except OSError as exc:
            raise BackupError("The RomanDrive database dump could not be verified.") from exc

    def _snapshot_sources(self, commit_sha: str, database_dump: Path, env: dict[str, str]) -> dict[str, str]:
        digest = hashlib.sha256()
        with database_dump.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        manifest = {
            "format_version": 1,
            "application": "romandrive",
            "release_commit": commit_sha,
            "created_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "database_dump_sha256": digest.hexdigest(),
            "contents": ["/srv/data/romandrive", "/srv/apps/romandrive/config", "database.dump"],
        }
        manifest_path = database_dump.parent / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        os.chmod(manifest_path, 0o600)
        output = self._restic(
            [
                "backup", "--json", "--host", "roman-server", "--tag", "romandrive",
                "--tag", f"release-{commit_sha}", str(self.paths.data), str(self.paths.config_root), str(database_dump.parent),
            ],
            env,
            timeout=3600,
        )
        summaries: list[dict[str, Any]] = []
        for line in output.splitlines():
            try:
                row = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(row, dict) and row.get("message_type") == "summary":
                summaries.append(row)
        if not summaries:
            raise BackupError("Restic did not produce a verified RomanDrive snapshot summary.")
        snapshot_id = summaries[-1].get("snapshot_id")
        if not isinstance(snapshot_id, str) or not SNAPSHOT_RE.fullmatch(snapshot_id):
            raise BackupError("Restic returned an invalid RomanDrive snapshot identity.")
        listed = _safe_json_bytes(self._restic(["snapshots", "--json", snapshot_id], env, timeout=90), "Restic snapshot listing")
        if not isinstance(listed, list) or not any(item.get("id", "").startswith(snapshot_id) for item in listed if isinstance(item, dict)):
            raise BackupError("The new RomanDrive snapshot was not present in the encrypted repository.")
        metadata = self._restic(["cat", "snapshot", snapshot_id], env, timeout=90)
        parsed_metadata = _safe_json_bytes(metadata, "Restic snapshot metadata")
        if not isinstance(parsed_metadata, dict) or not isinstance(parsed_metadata.get("paths"), list):
            raise BackupError("The RomanDrive snapshot metadata did not pass verification.")
        return {"snapshot_id": snapshot_id, "snapshot_sha256": hashlib.sha256(metadata).hexdigest()}

    def snapshot(self, commit_sha: str) -> dict[str, Any]:
        if not COMMIT_RE.fullmatch(commit_sha):
            raise BackupError("The RomanDrive release identity is invalid.")
        _, _, env = self._load_configuration()
        self._verify_mount()
        self._verify_sources()
        # The deployment controller holds the app lock, pauses cron, places the
        # route in maintenance, and removes the old app and web containers before
        # invoking this command. Refuse a snapshot while either named release is
        # still present so the database and file tree cannot drift during capture.
        release_id = commit_sha[:12]
        for name in (f"{APP_PREFIX}{release_id}", f"{WEB_PREFIX}{release_id}"):
            result = self._docker(["inspect", "--type=container", "--format", "{{.State.Status}}", name], timeout=15)
            if result.returncode == 0 or b"no such container" not in result.stderr.lower() and b"no such object" not in result.stderr.lower():
                raise BackupError("The RomanDrive release containers were not safely quiesced for backup.")
        self.paths.work.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.paths.work, 0o700)
        try:
            with tempfile.TemporaryDirectory(prefix="snapshot-", dir=self.paths.work) as temporary:
                dump = Path(temporary) / "database.dump"
                self._database_dump(dump)
                result = self._snapshot_sources(commit_sha, dump, env)
        except OSError as exc:
            raise BackupError("The RomanDrive backup staging directory is unavailable.") from exc
        return {"ok": True, "verified": True, **result}

    def _state_release(self) -> tuple[str, str, str]:
        self._secure_regular(self.paths.state, minimum_bytes=2)
        state = _safe_json_bytes(self.paths.state.read_bytes(), "RomanDrive release state")
        active = state.get("active") if isinstance(state, dict) else None
        commit_sha = active.get("commit_sha") if isinstance(active, dict) else None
        app_name = active.get("container") if isinstance(active, dict) else None
        web_name = active.get("web_container") if isinstance(active, dict) else None
        if not isinstance(commit_sha, str) or not COMMIT_RE.fullmatch(commit_sha):
            raise BackupError("The active RomanDrive release state is invalid.")
        if app_name != f"{APP_PREFIX}{commit_sha[:12]}" or web_name != f"{WEB_PREFIX}{commit_sha[:12]}":
            raise BackupError("The active RomanDrive container identities are invalid.")
        return commit_sha, app_name, web_name

    def _inspect_active(self, name: str, component: str) -> None:
        result = self._docker(["inspect", "--type=container", "--format", "{{json .}}", name], timeout=15)
        if result.returncode != 0 or not isinstance(result.stdout, bytes):
            raise BackupError("The active RomanDrive container could not be verified.")
        payload = _safe_json_bytes(result.stdout, "Docker container identity")
        if not isinstance(payload, dict):
            raise BackupError("The active RomanDrive container identity is invalid.")
        config = payload.get("Config") if isinstance(payload.get("Config"), dict) else {}
        host = payload.get("HostConfig") if isinstance(payload.get("HostConfig"), dict) else {}
        labels = config.get("Labels") if isinstance(config.get("Labels"), dict) else {}
        state = payload.get("State") if isinstance(payload.get("State"), dict) else {}
        expected_user = "70:70" if component == "database" else "33:33"
        expected_mounts = {
            "app": {
                ("/srv/data/romandrive", "/var/lib/romandrive", True),
                ("/srv/apps/romandrive/html", "/var/www/html", True),
                ("/srv/apps/romandrive/config", "/var/www/html/config", True),
                ("/run/roman-platform/romandrive-quota", "/run/romandrive-quota", False),
                ("/etc/roman-platform/romandrive/postgres-app-password", "/run/secrets/romandrive_app_db_password", False),
                ("/etc/roman-platform/romandrive/nextcloud-admin-user", "/run/secrets/romandrive_admin_user", False),
                ("/etc/roman-platform/romandrive/nextcloud-admin-password", "/run/secrets/romandrive_admin_password", False),
            },
            "web": {
                ("/srv/apps/romandrive/html", "/var/www/html", False),
                ("/srv/data/romandrive/work/nginx-body", "/var/lib/romandrive/work/nginx-body", True),
            },
            "database": {
                ("/srv/databases/romandrive/postgresql", "/var/lib/postgresql", True),
                ("/etc/roman-platform/romandrive/postgres-admin-password", "/run/secrets/romandrive_postgres_admin_password", False),
                ("/etc/roman-platform/romandrive/postgres-app-password", "/run/secrets/romandrive_app_db_password", False),
                ("/etc/roman-platform/romandrive/postgres-backup-password", "/run/secrets/romandrive_backup_db_password", False),
                ("/opt/roman-platform/controller/romandrive-db-init.sh", "/docker-entrypoint-initdb.d/10-create-app-role.sh", False),
            },
        }.get(component)
        mounts = payload.get("Mounts")
        actual_mounts = {
            (item.get("Source"), item.get("Destination"), item.get("RW"))
            for item in mounts if isinstance(item, dict)
        } if isinstance(mounts, list) else set()
        if (
            expected_mounts is None
            or labels.get("roman.platform.app") != "romandrive"
            or labels.get("roman.platform.profile") != "stateful-web"
            or labels.get("roman.platform.component") != component
            or state.get("Running") is not True
            or config.get("User") != expected_user
            or host.get("ReadonlyRootfs") is not True
            or host.get("PortBindings") not in (None, {})
            or actual_mounts != expected_mounts
        ):
            raise BackupError("The active RomanDrive container does not match its registered identity.")

    def _occ(self, app_name: str, arguments: list[str]) -> bytes:
        command = ["exec", "--user", "33:33", app_name, "php", "-d", "memory_limit=128M", "/var/www/html/occ", *arguments]
        result = self._docker(command, timeout=120)
        if result.returncode != 0 or not isinstance(result.stdout, bytes):
            raise BackupError("A fixed Nextcloud maintenance command failed.")
        return result.stdout

    def scheduled_snapshot(self) -> dict[str, Any]:
        """Take one consistent daily backup while holding the deployment lock."""
        if self.require_root and os.geteuid() != 0:
            raise BackupError("The scheduled RomanDrive backup must run as root.")
        config, _, env = self._load_configuration()
        self._verify_mount()
        self._verify_sources()
        try:
            if fcntl is None:
                raise BackupError("The scheduled RomanDrive backup requires Linux file locking.")
            self.paths.work.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_path = self.paths.app_lock
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
            lock_handle = lock_path.open("a+")
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError) as exc:
            raise BackupError("A RomanDrive deployment or backup operation is already active.") from exc
        try:
            timer_was_active = self._unit_active(CRON_TIMER)
            maintenance_enabled = False
            app_stopped = False
            web_stopped = False
            app_name = ""
            web_name = ""
            snapshot: dict[str, str] | None = None
            try:
                commit_sha, app_name, web_name = self._state_release()
                self._inspect_active(EXPECTED_DB_CONTAINER, "database")
                self._inspect_active(app_name, "app")
                self._inspect_active(web_name, "web")
                if timer_was_active:
                    self._systemctl(["stop", CRON_TIMER])
                deadline = time.monotonic() + 600
                while self._unit_active(CRON_SERVICE):
                    if time.monotonic() >= deadline:
                        raise BackupError("RomanDrive background jobs did not finish before the backup window.")
                    time.sleep(1)
                status = _safe_json_bytes(self._occ(app_name, ["status", "--output=json"]), "Nextcloud status")
                if not isinstance(status, dict) or status.get("installed") is not True or status.get("maintenance") is not False:
                    raise BackupError("Nextcloud is not in a safe state for a scheduled backup.")
                self._occ(app_name, ["maintenance:mode", "--on"])
                maintenance_enabled = True
                web_stopped = True
                stopped_web = self._docker(["stop", "--time", "30", web_name], timeout=45)
                if stopped_web.returncode != 0:
                    raise BackupError("The RomanDrive web container did not stop for its scheduled backup.")
                app_stopped = True
                stopped_app = self._docker(["stop", "--time", "30", app_name], timeout=45)
                if stopped_app.returncode != 0:
                    raise BackupError("The RomanDrive application container did not stop for its scheduled backup.")
                with tempfile.TemporaryDirectory(prefix="scheduled-", dir=self.paths.work) as temporary:
                    dump = Path(temporary) / "database.dump"
                    self._database_dump(dump)
                    snapshot = self._snapshot_sources(commit_sha, dump, env)
            finally:
                recovery_errors: list[str] = []
                if app_stopped:
                    result = self._docker(["start", app_name], timeout=60)
                    if result.returncode != 0:
                        recovery_errors.append("app")
                if web_stopped:
                    result = self._docker(["start", web_name], timeout=60)
                    if result.returncode != 0:
                        recovery_errors.append("web")
                if maintenance_enabled and "app" not in recovery_errors:
                    try:
                        self._occ(app_name, ["maintenance:mode", "--off"])
                    except BackupError:
                        recovery_errors.append("maintenance")
                if timer_was_active:
                    try:
                        self._systemctl(["start", CRON_TIMER])
                    except BackupError:
                        recovery_errors.append("cron")
                if recovery_errors:
                    raise BackupError("RomanDrive backup recovery could not restore every previously active component.")
            if snapshot is None:
                raise BackupError("The RomanDrive backup did not produce a verified snapshot.")
            self._restic(["forget", "--tag", "romandrive", "--keep-daily", str(config["retention_days"]), "--prune"], env, timeout=3600)
            return {"ok": True, "verified": True, **snapshot}
        finally:
            lock_handle.close()

    def _systemctl(self, arguments: list[str]) -> None:
        result = self._run([str(SYSTEMCTL), *arguments], timeout=60)
        if result.returncode != 0:
            raise BackupError("A fixed RomanDrive systemd operation failed.")

    def _unit_active(self, unit: str) -> bool:
        result = self._run([str(SYSTEMCTL), "is-active", "--quiet", unit], timeout=15)
        if result.returncode not in {0, 3, 4}:
            raise BackupError("RomanDrive background-job state could not be verified.")
        return result.returncode == 0


def _emit(payload: dict[str, Any], code: int = 0) -> int:
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="operation", required=True)
    subparsers.add_parser("preflight")
    snapshot_parser = subparsers.add_parser("snapshot")
    snapshot_parser.add_argument("--commit-sha", required=True)
    subparsers.add_parser("scheduled-snapshot")
    subparsers.add_parser("check")
    subparsers.add_parser("retention")
    arguments = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise BackupError("The RomanDrive backup adapter requires its root-owned service identity.")
        def safe_shutdown(signum: int, frame: Any) -> None:
            del signum, frame
            raise BackupError("The RomanDrive backup received a shutdown request and is restoring service state.")

        signal.signal(signal.SIGTERM, safe_shutdown)
        signal.signal(signal.SIGINT, safe_shutdown)
        adapter = BackupAdapter()
        if arguments.operation == "preflight":
            return _emit(adapter.preflight())
        if arguments.operation == "snapshot":
            return _emit(adapter.snapshot(arguments.commit_sha))
        if arguments.operation == "scheduled-snapshot":
            return _emit(adapter.scheduled_snapshot())
        if arguments.operation in {"check", "retention"}:
            config, _, env = adapter._load_configuration()
            adapter._verify_mount()
            if arguments.operation == "check":
                adapter._restic(["check"], env, timeout=3600)
                return _emit({"ok": True, "verified": True})
            adapter._restic(["forget", "--tag", "romandrive", "--keep-daily", str(config["retention_days"]), "--prune"], env, timeout=3600)
            return _emit({"ok": True, "retention_applied": True})
        raise BackupError("The requested RomanDrive backup operation is unsupported.")
    except BackupError:
        return _emit({"ok": False, "error": "roman_drive_backup_not_ready_or_operation_failed"}, 2)


if __name__ == "__main__":
    raise SystemExit(main())
