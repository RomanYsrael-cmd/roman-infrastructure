#!/usr/bin/env bash
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != "true" || "${CI:-}" != "true" ]]; then
	printf '%s\n' 'This disposable ext4 test is restricted to an isolated GitHub Actions runner.' >&2
	exit 2
fi
for command in mke2fs losetup blkid mount mountpoint chattr python3; do
	command -v "$command" >/dev/null || {
		printf 'Required preinstalled command is unavailable: %s\n' "$command" >&2
		exit 2
	}
done
sudo -n true

runner_temp=${RUNNER_TEMP:?RUNNER_TEMP is required}
runner_temp=$(realpath -e -- "$runner_temp")
if [[ "$(id -u)" -eq 0 && "$runner_temp" == /root/* ]]; then
	# The isolated infrastructure runner service runs as root, and its default
	# RUNNER_TEMP is beneath /root. Use shared temporary storage so the
	# deliberately unprivileged quota writer can traverse the test fixture.
	runner_temp=$(realpath -e -- /tmp)
fi
work_dir=$(mktemp -d -- "$runner_temp/romandrive-ext4-quota.XXXXXX")
case "$work_dir" in
	"$runner_temp"/romandrive-ext4-quota.*) ;;
	*) printf '%s\n' 'Disposable quota fixture escaped RUNNER_TEMP.' >&2; exit 2 ;;
esac
if [[ "$(id -u)" -eq 0 ]]; then
	# Permit the test writer to traverse this unique directory. Its image file
	# remains root-only and the mounted data directory is limited to the test GID.
	chmod 0755 -- "$work_dir"
fi
image="$work_dir/filesystem.ext4"
mount_dir="$work_dir/mount"
loop_device=
uuid_link=
uuid_link_created=false
cleanup() {
	if mountpoint -q -- "$mount_dir"; then
		sudo -n umount -- "$mount_dir" || true
	fi
	if [[ "$uuid_link_created" == true && -n "$uuid_link" && -L "$uuid_link" && -n "$loop_device" ]]; then
		link_target=$(readlink -f -- "$uuid_link" || true)
		loop_target=$(readlink -f -- "$loop_device" || true)
		if [[ -n "$link_target" && "$link_target" == "$loop_target" ]]; then
			sudo -n rm -- "$uuid_link"
		fi
	fi
	if [[ -n "$loop_device" ]]; then
		sudo -n losetup --detach "$loop_device" || true
	fi
	rmdir -- "$mount_dir" 2>/dev/null || true
	rm -f -- "$image"
	rmdir -- "$work_dir" 2>/dev/null || true
}
trap cleanup EXIT

truncate -s 256M -- "$image"
sudo -n mke2fs -F -t ext4 -O project,quota -E quotatype=prjquota "$image" >/dev/null
loop_device=$(sudo -n losetup --find --show "$image")
filesystem_uuid=$(sudo -n blkid -s UUID -o value -- "$loop_device")
[[ "$filesystem_uuid" =~ ^[0-9a-fA-F-]{36}$ ]]
[[ -d /dev/disk/by-uuid ]]
uuid_link="/dev/disk/by-uuid/$filesystem_uuid"
loop_target=$(readlink -f -- "$loop_device")
for attempt in 1 2 3 4 5; do
	if [[ -e "$uuid_link" || -L "$uuid_link" ]]; then
		if [[ "$(readlink -f -- "$uuid_link")" != "$loop_target" ]]; then
			printf '%s\n' 'Random fixture UUID unexpectedly collides with a different device alias.' >&2
			exit 2
		fi
		break
	fi
	if sudo -n ln -s -- "$loop_device" "$uuid_link" 2>/dev/null; then
		uuid_link_created=true
		break
	fi
	sleep 0.2
done
if [[ ! -L "$uuid_link" || "$(readlink -f -- "$uuid_link")" != "$loop_target" ]]; then
	printf '%s\n' 'Could not establish the temporary filesystem UUID alias safely.' >&2
	exit 2
fi
mkdir -- "$mount_dir"
sudo -n mount -t ext4 -o prjquota -- "$loop_device" "$mount_dir"
sudo -n env PYTHONPATH=deploy/romandrive-storage python3 - "$mount_dir" <<'PY'
import sys
from pathlib import Path

import provision

project_root = Path(sys.argv[1])
provision.PROJECT_ROOT = project_root
if not provision.ensure_layout(project_root):
    raise SystemExit("The new RomanDrive ext4 fixture was unexpectedly already initialized.")
print("Fixed RomanDrive project directories initialized on the disposable ext4 fixture.")
PY

sudo -n env \
	PYTHONPATH=deploy/romandrive-quota/package \
	ROMANDRIVE_TEST_UUID="$filesystem_uuid" \
	ROMANDRIVE_TEST_MOUNT="$mount_dir" \
	python3 - <<'PY'
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

from romandrive_quota import host

mount = Path(os.environ["ROMANDRIVE_TEST_MOUNT"])
project = mount
data = project / "data"
work = project / "work"
quota_limit = 16 * 1024 * 1024

with mock.patch.object(host, "EXPECTED_UUID", os.environ["ROMANDRIVE_TEST_UUID"]), \
     mock.patch.object(host, "MOUNT_PATH", mount), \
     mock.patch.object(host, "PROJECT_ROOT", project), \
     mock.patch.object(host, "_verify_backing_image"):
    host._verify_mount_and_project()
    status = Path("/proc/self/status").read_text(encoding="ascii")
    effective_caps = int(next(line.split()[1] for line in status.splitlines() if line.startswith("CapEff:")), 16)
    print(f"Disposable quota test identity: euid={os.geteuid()} cap_sys_admin={bool(effective_caps & (1 << 21))}")
    for directory in (project, data, work):
        attributes = subprocess.run(
            ["lsattr", "-p", "-d", "--", str(directory)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split()
        if len(attributes) < 3 or attributes[0] != str(host.PROJECT_ID) or "P" not in attributes[1]:
            raise SystemExit(f"Project identity/inheritance was not applied to {directory}.")

    print(f"Initial kernel project quota (used bytes, hard-limit bytes): {host._project_quota()}")
    host._set_project_hard_limit(quota_limit)
    used_before, hard_limit = host._project_quota()
    if hard_limit != quota_limit:
        raise SystemExit("Kernel project quota did not report the exact initial hard limit.")

    large_file = data / "synthetic-over-limit.bin"
    sudo_uid = int(os.environ.get("SUDO_UID", "0"))
    if sudo_uid > 0:
        writer_uid = sudo_uid
        writer_gid = int(os.environ["SUDO_GID"])
    else:
        # The isolated Roman Infrastructure runner executes as root so this
        # test can mount a disposable loop-backed ext4 image. Use nobody for
        # the quota-limited writer in that runner mode.
        import pwd

        writer = pwd.getpwnam("nobody")
        writer_uid = writer.pw_uid
        writer_gid = writer.pw_gid
    if writer_uid == 0:
        raise SystemExit("The disposable quota test needs a non-root CI writer.")
    os.chown(data, writer_uid, writer_gid)
    writer_script = r"""
import errno
import json
import os
import sys

path = sys.argv[1]
if os.geteuid() == 0:
    raise SystemExit("writer unexpectedly retained root identity")
quota_was_enforced = False
with open(path, "wb", buffering=0) as output:
    for _ in range(128):
        try:
            output.write(b"R" * (256 * 1024))
            os.fsync(output.fileno())
        except OSError as error:
            if error.errno != errno.EDQUOT:
                raise
            quota_was_enforced = True
            break
print(json.dumps({"uid": os.geteuid(), "quota_enforced": quota_was_enforced}))
"""

    def drop_to_ci_writer() -> None:
        if hasattr(os, "setgroups"):
            # Keep the provisioned RomanDrive storage group so the fixture
            # writer can traverse the root-owned project root. The data
            # directory itself is then owned by this isolated CI writer.
            os.setgroups([42045])
        os.setgid(writer_gid)
        os.setuid(writer_uid)

    writer_result = subprocess.run(
        [sys.executable, "-c", writer_script, str(large_file)],
        check=True,
        capture_output=True,
        text=True,
        preexec_fn=drop_to_ci_writer,
    )
    writer_state = json.loads(writer_result.stdout)
    quota_was_enforced = writer_state["quota_enforced"] is True
    used_after_attempt, reported_limit = host._project_quota()
    file_attributes = subprocess.run(
        ["lsattr", "-p", "-d", "--", str(large_file)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    print(
        "Post-write fixture state: "
        f"writer_uid={writer_state['uid']} quota_enforced={quota_was_enforced} "
        f"used_bytes={used_after_attempt} "
        f"hard_limit_bytes={reported_limit} file_size={large_file.stat().st_size} "
        f"file_project_attributes={file_attributes}"
    )
    if not quota_was_enforced:
        raise SystemExit("ext4 did not reject a write beyond the project hard quota with EDQUOT.")

    used_after, hard_limit = host._project_quota()
    if not (used_before < used_after <= hard_limit):
        raise SystemExit("Project usage did not remain inside the kernel hard quota after rejection.")

    original_size = large_file.stat().st_size
    if original_size == 0 or large_file.read_bytes()[:1] != b"R":
        raise SystemExit("The partially uploaded fixture file was not preserved and readable.")

    lowered_limit = 1 * 1024 * 1024
    host._set_project_hard_limit(lowered_limit)
    used_after_reduction, hard_limit = host._project_quota()
    if hard_limit != lowered_limit or used_after_reduction < original_size:
        raise SystemExit("Quota reduction below current use did not retain the existing project usage.")
    if large_file.stat().st_size != original_size or large_file.read_bytes()[:1] != b"R":
        raise SystemExit("Reducing quota deleted or damaged existing user data.")

print("Disposable ext4 project quota enforced EDQUOT and preserved existing data after reduction.")
PY

sudo -n umount -- "$mount_dir"
sudo -n mount -t ext4 -o prjquota -- "$loop_device" "$mount_dir"
sudo -n env \
	PYTHONPATH=deploy/romandrive-quota/package \
	ROMANDRIVE_TEST_UUID="$filesystem_uuid" \
	ROMANDRIVE_TEST_MOUNT="$mount_dir" \
	python3 - <<'PY'
import os
from pathlib import Path
from unittest import mock

from romandrive_quota import host

mount = Path(os.environ["ROMANDRIVE_TEST_MOUNT"])
project = mount
with mock.patch.object(host, "EXPECTED_UUID", os.environ["ROMANDRIVE_TEST_UUID"]), \
     mock.patch.object(host, "MOUNT_PATH", mount), \
     mock.patch.object(host, "PROJECT_ROOT", project), \
     mock.patch.object(host, "_verify_backing_image"):
    host._verify_mount_and_project()
    used, hard_limit = host._project_quota()
    if hard_limit != 1 * 1024 * 1024 or used < hard_limit:
        raise SystemExit("Project quota or usage did not persist across unmount/remount.")
    if (project / "data" / "synthetic-over-limit.bin").read_bytes()[:1] != b"R":
        raise SystemExit("User data did not persist across unmount/remount.")

print("Disposable ext4 project quota and existing data persisted across unmount/remount.")
PY
