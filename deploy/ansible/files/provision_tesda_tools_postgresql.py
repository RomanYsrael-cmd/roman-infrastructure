#!/usr/bin/env python3
"""Create the isolated TESDA database and root-only runtime credentials."""

from __future__ import annotations

import os
import secrets
import stat
import string
import subprocess
import sys
import tempfile
from pathlib import Path


CONFIG = Path("/etc/roman-platform/tesda-tools")
DATABASE = "tesda_tools"
APP_ROLE = "tesda_tools_app"
MIGRATOR_ROLE = "tesda_tools_migrator"
OBSERVER_ROLE = "tesda_tools_observer"
GATEWAY = "172.30.75.1"
ALPHANUMERIC = string.ascii_letters + string.digits


def _secret() -> str:
    return "".join(secrets.choice(ALPHANUMERIC) for _ in range(64))


def _read_env(path: Path) -> dict[str, str] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or path.is_symlink() or info.st_uid != 0 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError("an application credential file has unsafe ownership or permissions")
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if not key or key in result or "\n" in value or "\r" in value:
            raise RuntimeError("an application credential file is malformed")
        result[key] = value
    return result


def _write_env(path: Path, values: dict[str, str]) -> None:
    content = "".join(f"{key}={value}\n" for key, value in values.items())
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def _psql(sql: str, *, database: str = "postgres") -> str:
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", "postgres", "--", "/usr/bin/psql", "--no-psqlrc", "--quiet", "--tuples-only", "--no-align", "--set=ON_ERROR_STOP=1", "--dbname", database],
        input=sql,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("TESDA PostgreSQL setup failed")
    return result.stdout.strip()


def main() -> int:
    os.umask(0o077)
    changed = False
    CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
    if CONFIG.is_symlink() or CONFIG.stat().st_uid != 0:
        raise RuntimeError("the application secrets directory is not root-managed")
    CONFIG.chmod(0o700)

    paths = {
        name: CONFIG / name
        for name in ("database.env", "migration.env", "writer-observer.env", "web.env", "worker.env", "monitoring.env")
    }
    existing = {name: _read_env(path) for name, path in paths.items()}
    database_exists = _psql(
        "SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'tesda_tools');"
    ) == "t"
    database_files = ("database.env", "migration.env", "writer-observer.env")
    if database_exists and any(existing[name] is None for name in database_files):
        raise RuntimeError("the existing TESDA database lacks its original credential files; refusing to reset credentials")

    def password(file_name: str, key: str) -> str:
        values = existing[file_name]
        if values is None:
            return _secret()
        value = values.get(key, "")
        if len(value) < 32 or any(character not in ALPHANUMERIC for character in value):
            raise RuntimeError("a TESDA PostgreSQL credential is malformed")
        return value

    app_password = password("database.env", "DB_PASSWORD")
    migration_password = password("migration.env", "DB_PASSWORD")
    observer_password = password("writer-observer.env", "DB_PASSWORD")
    web_values = existing["web.env"] or {}
    worker_values = existing["worker.env"] or {}
    monitoring_values = existing["monitoring.env"] or {}
    metrics_token = web_values.get("TESDA_METRICS_TOKEN") or monitoring_values.get("METRICS_TOKEN") or _secret()
    session_secret = web_values.get("TESDA_SESSION_SECRET") or _secret()
    if len(metrics_token) < 32 or any(character not in ALPHANUMERIC for character in metrics_token):
        raise RuntimeError("the TESDA metrics credential is malformed")
    if len(session_secret) < 32 or any(character not in ALPHANUMERIC for character in session_secret):
        raise RuntimeError("the TESDA session credential is malformed")
    if web_values.get("TESDA_METRICS_TOKEN") and monitoring_values.get("METRICS_TOKEN") and web_values["TESDA_METRICS_TOKEN"] != monitoring_values["METRICS_TOKEN"]:
        raise RuntimeError("the TESDA application and monitoring metrics credentials do not match")

    jdbc_url = f"jdbc:postgresql://{GATEWAY}:5432/{DATABASE}"
    runtime_url = f"postgresql://{APP_ROLE}:{app_password}@{GATEWAY}:5432/{DATABASE}?sslmode=disable"
    values_by_file = {
        "database.env": {"DB_URL": jdbc_url, "DB_USERNAME": APP_ROLE, "DB_PASSWORD": app_password},
        "migration.env": {"DB_URL": jdbc_url, "DB_USERNAME": MIGRATOR_ROLE, "DB_PASSWORD": migration_password},
        "writer-observer.env": {"DB_URL": jdbc_url, "DB_USERNAME": OBSERVER_ROLE, "DB_PASSWORD": observer_password},
        "web.env": {"TESDA_DATABASE_URL": runtime_url, "TESDA_METRICS_TOKEN": metrics_token, "TESDA_SESSION_SECRET": session_secret},
        "worker.env": {"TESDA_DATABASE_URL": runtime_url},
        "monitoring.env": {"METRICS_TOKEN": metrics_token},
    }
    for name, values in values_by_file.items():
        if existing[name] is not None and existing[name] != values:
            raise RuntimeError("an existing TESDA application credential file differs from its database identity")
    for name, values in values_by_file.items():
        if existing[name] is None:
            _write_env(paths[name], values)
            changed = True

    role_sql = f"""\
SELECT 'CREATE ROLE tesda_tools_owner NOLOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='tesda_tools_owner') \\gexec
\\set app_password '{app_password}'
SELECT format('CREATE ROLE {APP_ROLE} LOGIN PASSWORD %L', :'app_password') WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{APP_ROLE}') \\gexec
ALTER ROLE {APP_ROLE} LOGIN PASSWORD :'app_password';
ALTER ROLE {APP_ROLE} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
\\set migration_password '{migration_password}'
SELECT format('CREATE ROLE {MIGRATOR_ROLE} LOGIN PASSWORD %L', :'migration_password') WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{MIGRATOR_ROLE}') \\gexec
ALTER ROLE {MIGRATOR_ROLE} LOGIN PASSWORD :'migration_password';
ALTER ROLE {MIGRATOR_ROLE} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
\\set observer_password '{observer_password}'
SELECT format('CREATE ROLE {OBSERVER_ROLE} LOGIN PASSWORD %L', :'observer_password') WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{OBSERVER_ROLE}') \\gexec
ALTER ROLE {OBSERVER_ROLE} LOGIN PASSWORD :'observer_password';
ALTER ROLE {OBSERVER_ROLE} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
GRANT tesda_tools_owner TO {MIGRATOR_ROLE};
GRANT pg_read_all_stats TO {OBSERVER_ROLE};
ALTER ROLE tesda_tools_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
"""
    _psql(role_sql)
    if not database_exists:
        _psql("CREATE DATABASE tesda_tools OWNER tesda_tools_owner ENCODING 'UTF8';")
        _psql("CREATE SCHEMA tesda_tools AUTHORIZATION tesda_tools_owner;", database=DATABASE)
        changed = True
    _psql(
        "REVOKE ALL ON DATABASE tesda_tools FROM PUBLIC;\n"
        f"GRANT CONNECT ON DATABASE tesda_tools TO {APP_ROLE}, {MIGRATOR_ROLE}, {OBSERVER_ROLE};\n"
        f"ALTER ROLE {APP_ROLE} IN DATABASE tesda_tools SET search_path TO tesda_tools;\n",
    )
    print(f"TESDA PostgreSQL provisioning complete; changed={str(changed).lower()}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"TESDA PostgreSQL provisioning failed ({type(exc).__name__}).", file=sys.stderr)
        raise SystemExit(1)
