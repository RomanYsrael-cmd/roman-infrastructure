from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from deploy.romandrive_network_guard import guard


VETH = "vethabc123"
MAC = guard.EXPECTED_MAC


class NetworkFixture:
    def __init__(self, root: Path, initial_qdisc: dict | None = None) -> None:
        self.root = root
        (root / guard.EXPECTED_BRIDGE / "bridge").mkdir(parents=True)
        (root / VETH).mkdir()
        self.qdisc = initial_qdisc or {"kind": "noqueue", "handle": "0:", "root": True, "options": {}}
        self.fdb: list[dict] = [{"mac": MAC, "ifname": VETH, "master": guard.EXPECTED_BRIDGE}]
        self.links: list[dict] = [{"ifname": VETH, "master": guard.EXPECTED_BRIDGE}]
        self.commands: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.commands.append(argv)
        if argv[:4] == [guard.BRIDGE_TOOL, "-j", "link", "show"]:
            payload = self.links
        elif argv[:5] == [guard.BRIDGE_TOOL, "-j", "fdb", "show", "br"]:
            payload = self.fdb
        elif argv[:5] == [guard.TC_TOOL, "-j", "-d", "qdisc", "show"]:
            payload = [self.qdisc]
        elif argv[:3] == [guard.TC_TOOL, "qdisc", "replace"]:
            self.qdisc = {
                "kind": "tbf",
                "handle": "1:",
                "root": True,
                "options": {
                    "rate": guard.RATE_BYTES_PER_SECOND,
                    "burst": guard.BURST_BYTES,
                    "limit": guard.LIMIT_BYTES,
                },
            }
            payload = []
        else:
            return subprocess.CompletedProcess(argv, 97, "", "unexpected command")
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")


class RomanDriveNetworkGuardTests(unittest.TestCase):
    def test_apply_installs_the_fixed_tbf_qdisc_and_check_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = NetworkFixture(root)
            self.assertTrue(guard.apply_guard(runner=runner, sys_class_net=root))
            self.assertIn(
                [guard.TC_TOOL, "qdisc", "replace", "dev", VETH, "root", "handle", "1:", "tbf", "rate", "32mbit", "burst", "64kb", "limit", "512kb"],
                runner.commands,
            )
            self.assertTrue(guard.check_guard(runner=runner, sys_class_net=root))
            self.assertEqual(sum(command[:3] == [guard.TC_TOOL, "qdisc", "replace"] for command in runner.commands), 1)

    def test_guard_does_not_apply_when_fixed_fpm_mac_is_not_present(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = NetworkFixture(root)
            runner.fdb = []
            self.assertFalse(guard.apply_guard(runner=runner, sys_class_net=root))
            self.assertFalse(any(command[0] == guard.TC_TOOL for command in runner.commands))

    def test_refuses_to_replace_an_unapproved_root_qdisc(self):
        unexpected = {"kind": "fq_codel", "handle": "0:", "root": True, "options": {}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = NetworkFixture(root, unexpected)
            with self.assertRaisesRegex(guard.GuardError, "unapproved root qdisc"):
                guard.apply_guard(runner=runner, sys_class_net=root)
            self.assertFalse(any(command[:3] == [guard.TC_TOOL, "qdisc", "replace"] for command in runner.commands))

    def test_refuses_a_tbf_with_unapproved_rate_or_queue_depth(self):
        altered = {
            "kind": "tbf", "handle": "1:", "root": True,
            "options": {"rate": 8_000_000, "burst": guard.BURST_BYTES, "limit": 10_000_000},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = NetworkFixture(root, altered)
            with self.assertRaisesRegex(guard.GuardError, "unapproved root qdisc"):
                guard.apply_guard(runner=runner, sys_class_net=root)

    def test_refuses_duplicate_fdb_mapping_and_unverified_bridge_membership(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = NetworkFixture(root)
            runner.fdb.append({"mac": MAC, "ifname": "vethsecond"})
            with self.assertRaisesRegex(guard.GuardError, "more than one"):
                guard._host_veth(runner, root)

            second = root / "second"
            runner = NetworkFixture(second)
            runner.links = [{"ifname": VETH, "master": "other-bridge"}]
            with self.assertRaisesRegex(guard.GuardError, "bridge membership"):
                guard._host_veth(runner, second)

    def test_refuses_missing_or_non_bridge_fixed_network_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertIsNone(guard._host_veth(lambda *_args, **_kwargs: None, root))
            (root / guard.EXPECTED_BRIDGE).mkdir()
            with self.assertRaisesRegex(guard.GuardError, "bridge is unavailable"):
                guard._host_veth(lambda *_args, **_kwargs: None, root)

    def test_numeric_and_text_qdisc_units_are_interpreted_without_guessing(self):
        self.assertEqual(guard._number("32Mbit", rate=True), 4_000_000)
        self.assertEqual(guard._number("64Kb", rate=False), 65_536)
        self.assertEqual(guard._number("64Kb/1", rate=False), 65_536)
        self.assertEqual(guard._number(524_288, rate=False), 524_288)
        self.assertIsNone(guard._number("32MB/s", rate=True))

    def test_verifies_real_iproute2_tbf_json_when_the_kernel_reports_latency(self):
        observed = {
            "kind": "tbf", "handle": "1:", "root": True,
            "options": {"rate": 4_000_000, "burst": "64Kb/1", "lat": 114_688, "linklayer": "ethernet"},
        }
        self.assertTrue(guard._is_expected_tbf(observed))
        observed["options"]["lat"] = 131_072
        self.assertFalse(guard._is_expected_tbf(observed))

    def test_installation_is_opt_in_and_helper_cannot_access_docker_socket(self):
        root = Path(__file__).resolve().parents[1]
        playbook = yaml.load((root / "ansible" / "install.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)[0]
        self.assertEqual(playbook["vars"]["install_romandrive_network_guard"], "false")
        tasks = {task["name"]: task for task in playbook["tasks"] if isinstance(task, dict) and task.get("name")}
        install = tasks["Install the fixed RomanDrive upload bandwidth guard"]
        self.assertEqual(install["ansible.builtin.copy"]["owner"], "root")
        self.assertEqual(install["ansible.builtin.copy"]["mode"], "0750")
        broker_gate = tasks["Require explicit broker installation before activation"]["ansible.builtin.assert"]["that"]
        self.assertIn("not (activate_romandrive_quota_broker | bool) or (install_romandrive_network_guard | bool)", broker_gate)
        quota_unit = (root / "romandrive-quota" / "systemd" / "romandrive-quota-guard.service").read_text(encoding="utf-8")
        quota_timer = (root / "romandrive-quota" / "systemd" / "romandrive-quota-guard.timer").read_text(encoding="utf-8")
        for required in (
            "ExecStartPost=/usr/bin/python3 -I /opt/roman-platform/bin/romandrive-network-guard.py",
            "CapabilityBoundingSet=CAP_SYS_ADMIN CAP_NET_ADMIN",
            "RestrictAddressFamilies=AF_UNIX AF_NETLINK",
            "MemoryMax=24M",
            "CPUQuota=2%",
            "TasksMax=4",
            "InaccessiblePaths=/run/docker.sock",
        ):
            with self.subTest(required=required):
                self.assertIn(required, quota_unit)
        self.assertIn("OnUnitActiveSec=5s", quota_timer)
        source = (root / "romandrive_network_guard" / "guard.py").read_text(encoding="utf-8")
        self.assertNotIn("DOCKER_SOCKET", source)
        self.assertNotIn("docker_get", source)

    def test_guard_source_checksum_manifest_matches_installed_script(self):
        root = Path(__file__).resolve().parents[1] / "romandrive_network_guard"
        lines = (root / "SHA256SUMS").read_text(encoding="ascii").splitlines()
        self.assertEqual(len(lines), 1)
        digest, relative = lines[0].split("  ", 1)
        self.assertEqual(relative, "guard.py")
        self.assertEqual(hashlib.sha256((root / relative).read_bytes()).hexdigest(), digest)


if __name__ == "__main__":
    unittest.main()
