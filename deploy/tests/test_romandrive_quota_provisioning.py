from __future__ import annotations

import json
import hashlib
from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK = yaml.load(
    (ROOT / "deploy" / "ansible" / "install.yml").read_text(encoding="utf-8"),
    Loader=yaml.BaseLoader,
)[0]
TASKS = {
    task["name"]: task
    for task in PLAYBOOK["tasks"]
    if isinstance(task, dict) and task.get("name")
}
BROKER = ROOT / "deploy" / "romandrive-quota"
STORAGE = ROOT / "deploy" / "romandrive-storage"


class RomanDriveQuotaProvisioningTests(unittest.TestCase):
    def test_host_broker_installation_and_activation_are_opt_in(self):
        self.assertEqual(PLAYBOOK["vars"]["install_romandrive_quota_broker"], "false")
        self.assertEqual(PLAYBOOK["vars"]["activate_romandrive_quota_broker"], "false")
        self.assertIn(
            "not (activate_romandrive_quota_broker | bool) or (install_romandrive_quota_broker | bool)",
            TASKS["Require explicit broker installation before activation"]["ansible.builtin.assert"]["that"],
        )
        for name in (
            "Create the fixed RomanDrive broker group",
            "Create root-owned RomanDrive broker directories",
            "Verify the fixed RomanDrive broker package checksums before installation",
            "Install the fixed RomanDrive quota broker package",
            "Create the default fail-closed RomanDrive quota policy only when absent",
            "Install RomanDrive quota broker systemd units",
        ):
            with self.subTest(task=name):
                self.assertEqual(TASKS[name]["when"], "install_romandrive_quota_broker | bool")
        checksum_task = TASKS["Verify the fixed RomanDrive broker package checksums before installation"]
        self.assertEqual(checksum_task["ansible.builtin.command"]["argv"][:2], ["sha256sum", "--check"])
        self.assertEqual(checksum_task["changed_when"], "false")
        for name in (
            "Activate the guarded RomanDrive quota broker socket",
            "Activate the downward-only RomanDrive quota guard timer",
            "Inspect the fixed RomanDrive storage group ID",
            "Require the RomanDrive storage group ID to be unused or correctly assigned",
            "Create the fixed RomanDrive storage group",
            "Verify the fixed RomanDrive storage provisioner checksum",
            "Inspect the Roman Platform helper directory before RomanDrive provisioning",
            "Require an existing root-owned Roman Platform helper directory",
            "Install the fixed RomanDrive storage provisioner",
            "Install the fixed RomanDrive image provisioner",
            "Prepare or verify the fully allocated RomanDrive storage image",
            "Install the fixed RomanDrive image mount unit",
            "Reload systemd and mount the fixed RomanDrive image",
            "Initialize the fixed RomanDrive project and initial quota",
            "Read the fixed RomanDrive project attributes",
            "Require project ID 42042 and inheritance on every RomanDrive directory",
        ):
            with self.subTest(task=name):
                self.assertEqual(TASKS[name]["when"], "activate_romandrive_quota_broker | bool")

    def test_activation_validates_fixed_filesystem_project_and_inheritance(self):
        mount = TASKS["Read the RomanDrive HDD mount identity before broker activation"]
        self.assertEqual(mount["ansible.builtin.command"]["argv"][-2:], ["--target", "/srv/data"])
        mount_assertions = TASKS["Require the exact ext4 backing HDD identity"]["ansible.builtin.assert"]["that"]
        joined = " ".join(mount_assertions)
        self.assertIn("dd635258-6475-4588-b5c5-5de99eeed185", joined)
        self.assertIn("'ext4'", joined)
        storage_group_lookup = TASKS["Inspect the fixed RomanDrive storage group ID"]["ansible.builtin.command"]
        self.assertEqual(storage_group_lookup["argv"], ["getent", "group", "42045"])
        storage_group = TASKS["Create the fixed RomanDrive storage group"]["ansible.builtin.group"]
        self.assertEqual(storage_group, {"name": "romandrive-storage", "gid": "42045", "system": "true", "state": "present"})
        checksum = TASKS["Verify the fixed RomanDrive storage provisioner checksum"]
        self.assertEqual(checksum["ansible.builtin.command"]["argv"][:2], ["sha256sum", "--check"])
        self.assertEqual(checksum["changed_when"], "false")
        install = TASKS["Install the fixed RomanDrive storage provisioner"]["ansible.builtin.copy"]
        self.assertEqual(install["dest"], "/opt/roman-platform/bin/romandrive-storage-provisioner")
        self.assertEqual(install["owner"], "root")
        self.assertEqual(install["group"], "root")
        self.assertEqual(install["mode"], "0750")
        initialize = TASKS["Initialize the fixed RomanDrive project and initial quota"]
        self.assertEqual(initialize["ansible.builtin.command"]["argv"], ["/opt/roman-platform/bin/romandrive-storage-provisioner"])
        self.assertEqual(initialize["changed_when"], "romandrive_storage_initialize.stdout == 'changed'")
        attributes = TASKS["Read the fixed RomanDrive project attributes"]
        self.assertEqual(attributes["ansible.builtin.command"]["argv"], ["lsattr", "-d", "-p", "--", "{{ item }}"])
        self.assertEqual(attributes["loop"], [
            "/srv/data/romandrive", "/srv/data/romandrive/data",
            "/srv/data/romandrive/work", "/srv/data/romandrive/lost+found",
        ])
        project_assertions = TASKS["Require project ID 42042 and inheritance on every RomanDrive directory"]["ansible.builtin.assert"]["that"]
        self.assertIn("item.stdout.split()[0] == '42042'", project_assertions)
        self.assertIn("'P' in item.stdout.split()[1]", project_assertions)
        image_provision = TASKS["Prepare or verify the fully allocated RomanDrive storage image"]["ansible.builtin.command"]
        self.assertEqual(image_provision["argv"], ["/opt/roman-platform/bin/romandrive-storage-image-provisioner"])
        mount_unit = (STORAGE / "srv-data-romandrive.mount").read_text(encoding="utf-8")
        self.assertIn("What=/srv/data/romandrive-storage.img", mount_unit)
        self.assertIn("Where=/srv/data/romandrive", mount_unit)
        self.assertIn("Options=loop,prjquota,nosuid,nodev", mount_unit)
        self.assertNotIn("/dev/sdd", mount_unit)

    def test_storage_image_is_preallocated_fixed_and_non_destructive(self):
        source = (STORAGE / "provision_image.py").read_text(encoding="utf-8")
        for required in (
            "os.posix_fallocate(fd, 0, IMAGE_SIZE_BYTES)",
            "_verify_mounted_image(mounted_image)",
            '"--mountpoint", str(IMAGE_MOUNTPOINT)',
            "st_blocks * 512 < info.st_size",
            "510_000_000_000",
            "100_000_000_000",
            "os.link(IMAGE_STAGING_PATH, IMAGE_PATH, follow_symlinks=False)",
            "Existing data at the RomanDrive mount point will not be hidden.",
        ):
            with self.subTest(required=required):
                self.assertIn(required, source)
        self.assertNotIn("unlink(IMAGE_PATH)", source)
        storage_source = (STORAGE / "provision.py").read_text(encoding="utf-8")
        self.assertIn("INITIAL_QUOTA_BYTES = 300_000_000_000", storage_source)
        self.assertIn("QUOTA_STATE_PATH.exists() or QUOTA_STATE_PATH.is_symlink()", storage_source)
        self.assertIn("EMPTY_PROJECT_TOLERANCE_BYTES", storage_source)

    def test_policy_starts_fail_closed_and_existing_policy_is_not_overwritten(self):
        policy = json.loads((BROKER / "quota.example.json").read_text(encoding="utf-8"))
        self.assertEqual(policy["filesystem_uuid"], "4b49e434-9887-4cf0-a04c-4e97ed76f998")
        self.assertEqual(policy["project_root"], "/srv/data/romandrive")
        self.assertEqual(policy["project_id"], 42042)
        self.assertEqual(policy["protected_headroom_bytes"], 100_000_000_000)
        self.assertTrue(policy["reservation_coverage_verified"])
        self.assertEqual(policy["non_romandrive_reserved_growth_bytes"], 0)
        self.assertEqual(policy["pending_unallocated_upload_reservations_bytes"], 0)
        self.assertEqual(policy["operational_safety_margin_bytes"], 10_000_000_000)
        task = TASKS["Create the default fail-closed RomanDrive quota policy only when absent"]
        self.assertEqual(task["ansible.builtin.copy"]["force"], "false")
        installed = TASKS["Install the fixed RomanDrive quota broker package"]["ansible.builtin.copy"]
        self.assertEqual(installed["owner"], "root")
        self.assertEqual(installed["group"], "root")
        self.assertEqual(installed["mode"], "0644")
        self.assertEqual(
            TASKS["Reject an unsafe RomanDrive quota policy file"]["ansible.builtin.assert"]["that"],
            [
                "romandrive_quota_policy_file.stat.isreg",
                "romandrive_quota_policy_file.stat.uid == 0",
                "romandrive_quota_policy_file.stat.mode == '0600'",
            ],
        )

    def test_systemd_broker_units_remain_fixed_scope_and_tightly_bounded(self):
        service = (BROKER / "systemd" / "romandrive-quota.service").read_text(encoding="utf-8")
        guard = (BROKER / "systemd" / "romandrive-quota-guard.service").read_text(encoding="utf-8")
        socket = (BROKER / "systemd" / "romandrive-quota.socket").read_text(encoding="utf-8")
        for unit in (service, guard):
            for required in (
                "User=root",
                "NoNewPrivileges=true",
                "ProtectSystem=strict",
                "ProtectHome=true",
                "SystemCallErrorNumber=EPERM",
            ):
                with self.subTest(required=required):
                    self.assertIn(required, unit)
            self.assertNotIn("/var/run/docker", unit)
        self.assertIn("CapabilityBoundingSet=CAP_SYS_ADMIN", service)
        self.assertIn("RestrictAddressFamilies=AF_UNIX", service)
        self.assertIn("CapabilityBoundingSet=CAP_SYS_ADMIN", guard)
        self.assertNotIn("CAP_NET_ADMIN", guard)
        self.assertIn("RestrictAddressFamilies=AF_UNIX", guard)
        self.assertNotIn("AF_NETLINK", guard)
        self.assertNotIn("ExecStartPost=", guard)
        self.assertIn("InaccessiblePaths=/run/docker.sock", guard)
        self.assertIn("ListenStream=/run/roman-platform/romandrive-quota/broker.sock", socket)
        self.assertIn("SocketGroup=romandrive-broker", socket)
        self.assertIn("SocketMode=0660", socket)
        self.assertIn("MemoryMax=32M", service)
        self.assertIn("CPUQuota=3%", service)
        self.assertIn("TasksMax=8", service)
        self.assertIn("MemoryMax=24M", guard)
        self.assertIn("CPUQuota=2%", guard)
        self.assertIn("TasksMax=4", guard)

    def test_installed_source_matches_the_recorded_revision_and_checksum_manifest(self):
        revision = (BROKER / "SOURCE_REVISION").read_text(encoding="ascii").strip()
        self.assertRegex(revision, r"^RomanYsrael-cmd/roman-drive@[0-9a-f]{40}$")
        sums = (BROKER / "SHA256SUMS").read_text(encoding="ascii").splitlines()
        self.assertEqual(len(sums), 7)
        for line in sums:
            digest, relative = line.split("  ", 1)
            source = BROKER / "package" / "romandrive_quota" / relative
            with self.subTest(source=relative):
                self.assertRegex(digest, r"^[0-9a-f]{64}$")
                normalized = source.read_bytes().replace(b"\r\n", b"\n")
                self.assertEqual(hashlib.sha256(normalized).hexdigest(), digest)


if __name__ == "__main__":
    unittest.main()
