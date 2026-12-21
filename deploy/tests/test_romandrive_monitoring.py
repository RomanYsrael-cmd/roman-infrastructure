from __future__ import annotations

import tempfile
import unittest
import os
import stat
from contextlib import AbstractContextManager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from deploy.monitoring import collect_romandrive as collector


def status_fixture() -> dict:
    return {
        "mount_verified": True,
        "filesystem_uuid": collector.EXPECTED_UUID,
        "filesystem_type": "ext4",
        "project_id": collector.EXPECTED_PROJECT_ID,
        "project_quota_active": True,
        "kernel_limit_matches_effective": True,
        "protected_headroom_bytes": collector.EXPECTED_HEADROOM_BYTES,
        "writes_blocked": False,
        "reservation_coverage_verified": True,
        "filesystem_capacity_bytes": 983_349_346_304,
        "filesystem_available_bytes": 971_805_298_688,
        "project_usage_bytes": 0,
        "configured_quota_bytes": 300_000_000_000,
        "effective_quota_bytes": 300_000_000_000,
        "effective_writable_bytes": 200_000_000_000,
        "remaining_write_budget_bytes": 250_000_000_000,
        "maximum_safe_total_quota_bytes": 300_000_000_000,
        "non_romandrive_reserved_growth_bytes": 10_000_000_000,
        "pending_unallocated_upload_reservations_bytes": 0,
        "operational_safety_margin_bytes": 20_000_000_000,
        "history": [{"personal": "must never become a metric"}],
    }


class RomanDriveMonitoringTests(unittest.TestCase):
    def test_metrics_collector_is_inside_the_registered_resource_budget(self):
        unit = (
            Path(__file__).resolve().parents[1]
            / "monitoring"
            / "systemd"
            / "romandrive-metrics.service"
        ).read_text(encoding="utf-8")
        self.assertIn("MemoryMax=24M", unit)
        self.assertIn("CPUQuota=2%", unit)
        self.assertIn("TasksMax=8", unit)
        self.assertIn("RestrictAddressFamilies=AF_UNIX AF_INET AF_NETLINK", unit)

    def test_upload_guard_probe_uses_only_the_fixed_root_owned_checker(self):
        script = Path("C:/fixed/romandrive-network-guard.py")
        info = SimpleNamespace(st_mode=stat.S_IFREG | 0o750, st_uid=0)
        captured = {}

        def runner(argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return SimpleNamespace(returncode=0)

        with mock.patch.object(Path, "lstat", return_value=info), \
             mock.patch.object(Path, "resolve", return_value=script):
            self.assertTrue(collector.probe_upload_guard(runner, script))
        self.assertEqual(captured["argv"], ["/usr/bin/python3", "-I", str(script), "--check"])
        self.assertEqual(captured["kwargs"]["timeout"], 3)

    def test_upload_guard_probe_fails_closed_for_untrusted_file_or_missing_qdisc(self):
        script = Path("C:/fixed/romandrive-network-guard.py")
        writable = SimpleNamespace(st_mode=stat.S_IFREG | 0o770, st_uid=0)
        with mock.patch.object(Path, "lstat", return_value=writable), \
             mock.patch.object(Path, "resolve", return_value=script):
            self.assertFalse(collector.probe_upload_guard(lambda *args, **kwargs: None, script))
        safe = SimpleNamespace(st_mode=stat.S_IFREG | 0o750, st_uid=0)
        with mock.patch.object(Path, "lstat", return_value=safe), \
             mock.patch.object(Path, "resolve", return_value=script):
            self.assertFalse(
                collector.probe_upload_guard(lambda *args, **kwargs: SimpleNamespace(returncode=1), script)
            )

    def test_private_health_probe_uses_only_the_fixed_trusted_host_and_local_forwarding(self):
        captured = {}

        class Response(AbstractContextManager):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, limit):
                self.assert_limit = limit
                return b'{"installed":true}'

        def opener(request, timeout):
            captured["request"] = request
            captured["timeout"] = timeout
            return Response()

        self.assertTrue(collector.probe_application(opener, "roman-server.tailnet.example"))
        request = captured["request"]
        self.assertEqual(request.full_url, collector.APPLICATION_HEALTH_URL)
        self.assertEqual(request.get_header("Host"), "roman-server.tailnet.example")
        self.assertEqual(request.get_header("X-forwarded-for"), "127.0.0.1")
        self.assertEqual(request.get_header("X-forwarded-proto"), "https")
        self.assertFalse(collector.probe_application(opener, "http://evil.example"))
        self.assertFalse(collector.probe_application(opener, None))

    def test_trusted_domain_reader_rejects_symlinks_duplicates_and_shell_text(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.env"
            path.write_text("ROMANDRIVE_TRUSTED_DOMAIN=roman-server.tailnet.example\n", encoding="ascii")
            self.assertEqual(collector.read_trusted_domain(path), "roman-server.tailnet.example")
            path.write_text(
                "ROMANDRIVE_TRUSTED_DOMAIN=roman-server.tailnet.example\n"
                "ROMANDRIVE_TRUSTED_DOMAIN=second.tailnet.example\n",
                encoding="ascii",
            )
            self.assertIsNone(collector.read_trusted_domain(path))
            path.write_text("ROMANDRIVE_TRUSTED_DOMAIN=bad;command\n", encoding="ascii")
            self.assertIsNone(collector.read_trusted_domain(path))

    def test_status_requires_exact_mount_project_and_quota_identity(self):
        good = status_fixture()
        self.assertTrue(collector.valid_status(good))
        for changed in (
            {**good, "filesystem_uuid": "00000000-0000-0000-0000-000000000000"},
            {**good, "project_id": collector.EXPECTED_PROJECT_ID + 1},
            {**good, "project_quota_active": False},
            {**good, "kernel_limit_matches_effective": False},
            {**good, "effective_quota_bytes": 300_000_000_001},
            {**good, "filesystem_available_bytes": good["filesystem_capacity_bytes"] + 1},
        ):
            with self.subTest(status=changed):
                self.assertFalse(collector.valid_status(changed))

    def test_safely_blocked_write_state_still_exports_readable_capacity(self):
        status = status_fixture()
        status.update(
            writes_blocked=True,
            reservation_coverage_verified=False,
            effective_quota_bytes=None,
            effective_writable_bytes=None,
            remaining_write_budget_bytes=None,
            maximum_safe_total_quota_bytes=None,
        )
        self.assertTrue(collector.valid_status(status))
        payload = collector.render_metrics(status, application_up=True)
        self.assertIn("romandrive_writes_blocked 1", payload)
        self.assertIn("romandrive_effective_quota_known 0", payload)
        self.assertIn("romandrive_application_up 1", payload)
        self.assertIn("romandrive_upload_bandwidth_guard_active 0", payload)

    def test_metrics_exclude_unapproved_broker_payload_and_personal_labels(self):
        payload = collector.render_metrics(status_fixture(), application_up=False)
        self.assertIn("romandrive_filesystem_available_bytes 971805298688", payload)
        self.assertIn("romandrive_application_up 0", payload)
        active_payload = collector.render_metrics(status_fixture(), application_up=True, upload_guard_active=True)
        self.assertIn("romandrive_upload_bandwidth_guard_active 1", active_payload)
        self.assertNotIn("personal", payload)
        self.assertNotIn("filename", payload)
        self.assertNotIn("{", payload)

    def test_broker_failure_fails_closed_and_application_health_remains_independent(self):
        payload = collector.collect_metrics(
            broker_reader=lambda: (_ for _ in ()).throw(OSError("fixture-only failure")),
            app_probe=lambda: True,
        )
        self.assertIn("romandrive_quota_broker_up 0", payload)
        self.assertIn("romandrive_writes_blocked 1", payload)
        self.assertIn("romandrive_application_up 1", payload)

    def test_metrics_file_is_atomically_replaced_with_fixed_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "romandrive.prom"
            collector.write_metrics(collector.render_metrics(status_fixture(), True), output)
            self.assertIn("romandrive_quota_broker_up 1", output.read_text(encoding="ascii"))
            if os.name == "posix":
                self.assertEqual(output.stat().st_mode & 0o777, 0o644)
            self.assertEqual(list(Path(directory).iterdir()), [output])


if __name__ == "__main__":
    unittest.main()
