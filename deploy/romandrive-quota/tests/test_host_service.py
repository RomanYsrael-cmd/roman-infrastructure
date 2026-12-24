"""Linux broker service checks (the host adapter uses Linux-only fcntl/ioctl)."""

import sys
import os
import json
import socket
import struct
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

if sys.platform != "linux":
    raise unittest.SkipTest("the quota service host adapter is Linux-only")

from romandrive_quota import host
from romandrive_quota import server


class QuotaServiceTests(unittest.TestCase):
    def test_capacity_admission_allows_multiple_writers_and_rejects_overcommit(self):
        service = host.QuotaService()
        capacity = 5_000_000_000
        stored = []

        def status():
            reserved = sum(item["reserved_bytes"] for item in stored)
            return {
                "writes_blocked": False,
                "kernel_limit_matches_effective": True,
                "unreserved_write_capacity_bytes": capacity - reserved,
            }

        def write_reservations(reservations):
            stored[:] = [dict(item) for item in reservations]

        with mock.patch.object(host, "_exclusive_state_lock", return_value=nullcontext()), \
             mock.patch.object(service, "_status", side_effect=status), \
             mock.patch.object(host, "_read_write_reservations", side_effect=lambda: [dict(item) for item in stored]), \
             mock.patch.object(host, "_atomic_reservations_write", side_effect=write_reservations):
            first = service.reserve_write(2_000_000_000)
            second = service.reserve_write(2_000_000_000)
            with self.assertRaises(host.BrokerError):
                service.reserve_write(1_000_000_001)

        self.assertRegex(first["lease_id"], r"^[0-9a-f]{32}$")
        self.assertRegex(second["lease_id"], r"^[0-9a-f]{32}$")
        self.assertNotEqual(first["lease_id"], second["lease_id"])
        self.assertEqual(len(stored), 2)
        self.assertEqual(sum(item["reserved_bytes"] for item in stored), 4_000_000_000)

    def test_unknown_streams_reserve_initial_capacity_and_grow_atomically(self):
        service = host.QuotaService()
        capacity = 7_000_000_000
        stored = []

        def status():
            reserved = sum(item["reserved_bytes"] for item in stored)
            return {
                "writes_blocked": False,
                "kernel_limit_matches_effective": True,
                "unreserved_write_capacity_bytes": capacity - reserved,
            }

        def write_reservations(reservations):
            stored[:] = [dict(item) for item in reservations]

        with mock.patch.object(host, "_exclusive_state_lock", return_value=nullcontext()), \
             mock.patch.object(service, "_status", side_effect=status), \
             mock.patch.object(host, "_read_write_reservations", side_effect=lambda: [dict(item) for item in stored]), \
             mock.patch.object(host, "_atomic_reservations_write", side_effect=write_reservations):
            unknown = service.reserve_write(None)
            known = service.reserve_write(2_000_000_000)
            grown = service.grow_write(unknown["lease_id"], 16_000_000)

        self.assertEqual(unknown["reserved_bytes"], host.INITIAL_UNKNOWN_WRITE_RESERVATION_BYTES)
        self.assertEqual(known["reserved_bytes"], 2_000_000_000)
        self.assertEqual(grown["reserved_bytes"], host.INITIAL_UNKNOWN_WRITE_RESERVATION_BYTES + 16_000_000)
        self.assertEqual(len(stored), 2)

    def test_legacy_client_keeps_full_capacity_reservation_for_safe_rollback(self):
        service = host.QuotaService()
        capacity = 5_000_000_000
        stored = []

        def status():
            reserved = sum(item["reserved_bytes"] for item in stored)
            return {
                "writes_blocked": False,
                "kernel_limit_matches_effective": True,
                "unreserved_write_capacity_bytes": capacity - reserved,
            }

        def write_reservations(reservations):
            stored[:] = [dict(item) for item in reservations]

        with mock.patch.object(host, "_exclusive_state_lock", return_value=nullcontext()), \
             mock.patch.object(service, "_status", side_effect=status), \
             mock.patch.object(host, "_read_write_reservations", side_effect=lambda: [dict(item) for item in stored]), \
             mock.patch.object(host, "_atomic_reservations_write", side_effect=write_reservations):
            first = service.reserve_write(2_000_000_000)
            legacy = service.reserve_all_write()
            with self.assertRaises(host.BrokerError):
                service.reserve_write(1)

        self.assertEqual(first["reserved_bytes"], 2_000_000_000)
        self.assertEqual(legacy["reserved_bytes"], 3_000_000_000)
        self.assertEqual(sum(item["reserved_bytes"] for item in stored), capacity)

    def test_simultaneous_capacity_claims_cannot_overcommit(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_directory = Path(temporary_directory)
            state_directory.chmod(0o750)
            lock_path = state_directory / "operation.lock"
            reservations_path = state_directory / "write-reservations.json"
            services = [host.QuotaService(), host.QuotaService()]
            barrier = threading.Barrier(2)
            results = []
            result_lock = threading.Lock()

            def status():
                active = host._read_write_reservations()
                reserved = sum(item["reserved_bytes"] for item in active)
                return {
                    "writes_blocked": False,
                    "kernel_limit_matches_effective": True,
                    "unreserved_write_capacity_bytes": max(0, 5 - reserved),
                }

            def attempt(service):
                barrier.wait(timeout=2)
                try:
                    result = service.reserve_write(3)
                except host.BrokerError:
                    result = None
                with result_lock:
                    results.append(result)

            with mock.patch.object(host, "STATE_DIR", state_directory), \
                 mock.patch.object(host, "STATE_LOCK_PATH", lock_path), \
                 mock.patch.object(host, "RESERVATIONS_PATH", reservations_path), \
                 mock.patch.object(host, "STATE_OWNER_UID", os.geteuid()), \
                 mock.patch.object(services[0], "_status", side_effect=status), \
                 mock.patch.object(services[1], "_status", side_effect=status):
                threads = [threading.Thread(target=attempt, args=(service,)) for service in services]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=3)
                self.assertTrue(all(not thread.is_alive() for thread in threads))
                self.assertEqual(len(host._read_write_reservations()), 1)
                self.assertEqual(sum(result is not None for result in results), 1)

    def test_expired_write_admissions_are_reaped_without_touching_live_leases(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_directory = Path(temporary_directory)
            state_directory.chmod(0o750)
            lease_file = state_directory / "write-reservations.json"
            expired = {"lease_id": "a" * 32, "reserved_bytes": 100, "expires_at_unix": 1}
            live = {"lease_id": "b" * 32, "reserved_bytes": 200, "expires_at_unix": int(host.time.time()) + 60}
            with mock.patch.object(host, "STATE_DIR", state_directory), \
                 mock.patch.object(host, "RESERVATIONS_PATH", lease_file), \
                 mock.patch.object(host, "STATE_OWNER_UID", os.geteuid()):
                lease_file.write_text(json.dumps([expired, live]), encoding="ascii")
                lease_file.chmod(0o600)
                upgraded_live = {**live, "consumed_bytes": 0}
                self.assertEqual(host._read_write_reservations(), [upgraded_live])
                self.assertEqual(json.loads(lease_file.read_text(encoding="ascii")), [upgraded_live])

    def test_reservation_ledger_rejects_more_than_its_safe_metadata_bound(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_directory = Path(temporary_directory)
            state_directory.chmod(0o750)
            lease_file = state_directory / "write-reservations.json"
            now = int(host.time.time()) + 60
            active = [
                {"lease_id": f"{index:032x}", "reserved_bytes": 1, "expires_at_unix": now}
                for index in range(host.MAX_WRITE_RESERVATION_STATE_RECORDS + 1)
            ]
            lease_file.write_text(json.dumps(active), encoding="ascii")
            lease_file.chmod(0o600)
            with mock.patch.object(host, "STATE_DIR", state_directory), \
                 mock.patch.object(host, "RESERVATIONS_PATH", lease_file), \
                 mock.patch.object(host, "STATE_OWNER_UID", os.geteuid()):
                with self.assertRaises(host.BrokerError):
                    host._read_write_reservations()
                self.assertEqual(json.loads(lease_file.read_text(encoding="ascii")), active)

    def test_live_write_admission_can_be_renewed_but_expired_lease_cannot(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_directory = Path(temporary_directory)
            state_directory.chmod(0o750)
            lease_file = state_directory / "write-reservations.json"
            lease_id = "a" * 32
            service = host.QuotaService()
            with mock.patch.object(host, "STATE_DIR", state_directory), \
                 mock.patch.object(host, "RESERVATIONS_PATH", lease_file), \
                 mock.patch.object(host, "STATE_OWNER_UID", os.geteuid()), \
                 mock.patch.object(host, "_verify_mount_and_project"), \
                 mock.patch.object(host.time, "time", return_value=10_000):
                host._atomic_reservations_write([{
                    "lease_id": lease_id,
                    "reserved_bytes": 1024,
                    "expires_at_unix": 10_001,
                }])
                renewed = service.renew_write(lease_id)
                self.assertTrue(renewed["lease_renewed"])
                self.assertEqual(renewed["expires_at_unix"], 10_000 + host.WRITE_RESERVATION_TTL_SECONDS)
                self.assertEqual(json.loads(lease_file.read_text(encoding="ascii"))[0]["expires_at_unix"], renewed["expires_at_unix"])

                host._atomic_reservations_write([{
                    "lease_id": lease_id,
                    "reserved_bytes": 1024,
                    "expires_at_unix": 9_999,
                }])
                with self.assertRaises(host.BrokerError):
                    service.renew_write(lease_id)
                self.assertEqual(json.loads(lease_file.read_text(encoding="ascii")), [])

    def test_consumption_is_idempotent_and_releases_only_committed_bytes(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_directory = Path(temporary_directory)
            state_directory.chmod(0o750)
            lease_file = state_directory / "write-reservations.json"
            lease_id = "a" * 32
            service = host.QuotaService()
            with mock.patch.object(host, "STATE_DIR", state_directory), \
                 mock.patch.object(host, "RESERVATIONS_PATH", lease_file), \
                 mock.patch.object(host, "STATE_OWNER_UID", os.geteuid()), \
                 mock.patch.object(host, "_verify_mount_and_project"), \
                 mock.patch.object(host.time, "time", return_value=10_000):
                host._atomic_reservations_write([{
                    "lease_id": lease_id,
                    "reserved_bytes": 4096,
                    "consumed_bytes": 0,
                    "expires_at_unix": 10_001,
                }])
                first = service.consume_write(lease_id, 1024)
                repeated = service.consume_write(lease_id, 1024)
                next_batch = service.consume_write(lease_id, 2048)

            self.assertEqual(first["reserved_bytes"], 3072)
            self.assertEqual(repeated, first)
            self.assertEqual(next_batch["reserved_bytes"], 2048)
            self.assertEqual(next_batch["consumed_bytes"], 2048)

    def _verify_mount_fixture(self, *, options, project_id, inherit, uuid_matches):
        with tempfile.TemporaryDirectory() as temporary_directory:
            mount_path = Path(temporary_directory)
            project_root = mount_path / "romandrive"
            project_root.mkdir()
            real_stat = os.stat
            mount_stat = real_stat(mount_path)
            device_number = os.makedev(os.major(mount_stat.st_dev), os.minor(mount_stat.st_dev))
            if not uuid_matches:
                device_number = os.makedev(os.major(mount_stat.st_dev) + 1, os.minor(mount_stat.st_dev))
            device_stat = type("DeviceStat", (), {"st_rdev": device_number})()

            def fixture_stat(path, *args, **kwargs):
                if os.fspath(path) == str(project_root):
                    values = list(real_stat(path, *args, **kwargs))
                    values[4] = 0  # the production project root must be root-owned
                    return os.stat_result(values)
                if os.fspath(path) == f"/dev/disk/by-uuid/{host.EXPECTED_UUID}":
                    return device_stat
                return real_stat(path, *args, **kwargs)

            def fixture_ioctl(_fd, _request, buffer, _mutate):
                flags = host.FS_XFLAG_PROJINHERIT if inherit else 0
                buffer[:20] = struct.pack("=5I", flags, 0, 0, project_id, 0)

            with mock.patch.object(host, "MOUNT_PATH", mount_path), \
                 mock.patch.object(host, "PROJECT_ROOT", project_root), \
                 mock.patch.object(host, "_mount_record", return_value=("ext4", set(options))), \
                 mock.patch.object(host, "_verify_backing_image"), \
                 mock.patch.object(host.os, "stat", side_effect=fixture_stat), \
                 mock.patch.object(host.fcntl, "ioctl", side_effect=fixture_ioctl):
                host._verify_mount_and_project()

    def test_mount_verification_accepts_only_fixed_identity_and_inherited_project(self):
        self._verify_mount_fixture(
            options={"rw", "prjquota"},
            project_id=host.PROJECT_ID,
            inherit=True,
            uuid_matches=True,
        )

    def test_mount_verification_rejects_missing_quota_option_wrong_uuid_or_project(self):
        cases = (
            {"options": {"rw"}, "project_id": host.PROJECT_ID, "inherit": True, "uuid_matches": True},
            {"options": {"rw", "prjquota"}, "project_id": host.PROJECT_ID, "inherit": True, "uuid_matches": False},
            {"options": {"rw", "pquota"}, "project_id": host.PROJECT_ID + 1, "inherit": True, "uuid_matches": True},
            {"options": {"rw", "prjquota"}, "project_id": host.PROJECT_ID, "inherit": False, "uuid_matches": True},
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaises(host.BrokerError):
                self._verify_mount_fixture(**case)

    def test_broker_and_guard_operations_share_an_exclusive_process_lock(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_directory = Path(temporary_directory)
            state_directory.chmod(0o750)
            first_has_lock = threading.Event()
            release_first = threading.Event()
            second_attempting = threading.Event()
            second_has_lock = threading.Event()

            def first_operation():
                with host._exclusive_state_lock():
                    first_has_lock.set()
                    release_first.wait(timeout=2)

            def second_operation():
                second_attempting.set()
                with host._exclusive_state_lock():
                    second_has_lock.set()

            with mock.patch.object(host, "STATE_DIR", state_directory), \
                 mock.patch.object(host, "STATE_LOCK_PATH", state_directory / "operation.lock"), \
                 mock.patch.object(host, "STATE_OWNER_UID", os.geteuid()):
                first = threading.Thread(target=first_operation)
                second = threading.Thread(target=second_operation)
                first.start()
                self.assertTrue(first_has_lock.wait(timeout=1))
                second.start()
                self.assertTrue(second_attempting.wait(timeout=1))
                self.assertFalse(second_has_lock.wait(timeout=0.1))
                release_first.set()
                first.join(timeout=1)
                second.join(timeout=1)
                self.assertFalse(first.is_alive())
                self.assertFalse(second.is_alive())
                self.assertTrue(second_has_lock.is_set())

    def test_matching_same_value_is_idempotent_without_history_write(self):
        service = host.QuotaService()
        current = {
            "configured_quota_bytes": 300_000_000_000,
            "kernel_limit_matches_effective": True,
            "reservation_coverage_verified": False,
            "project_usage_bytes": 100,
            "maximum_safe_total_quota_bytes": None,
            "kernel_hard_limit_bytes": 300_000_000_000,
            "history": [],
        }
        with mock.patch.object(host, "_exclusive_state_lock", return_value=nullcontext()), \
             mock.patch.object(service, "_status", return_value=current), \
             mock.patch.object(host, "_atomic_state_write") as write_state, \
             mock.patch.object(host, "_set_project_hard_limit") as set_limit:
            self.assertIs(service.set_configured_quota(300_000_000_000), current)
        write_state.assert_not_called()
        set_limit.assert_not_called()

    def test_status_is_read_only_when_reservations_are_unverified(self):
        service = host.QuotaService()
        image_path = mock.Mock()
        image_path.lstat.return_value = type("ImageStat", (), {"st_size": host.IMAGE_SIZE_BYTES, "st_blocks": host.IMAGE_SIZE_BYTES // 512})()
        fs = type("StatVfs", (), {"f_bavail": 100, "f_frsize": 4096, "f_blocks": 250_000})()
        config = {
            "protected_headroom_bytes": host.PROTECTED_HEADROOM_BYTES,
            "non_romandrive_reserved_growth_bytes": None,
            "pending_unallocated_upload_reservations_bytes": None,
            "operational_safety_margin_bytes": None,
            "reservation_coverage_verified": False,
        }
        with mock.patch.object(host, "_exclusive_state_lock", return_value=nullcontext()), \
             mock.patch.object(host, "_verify_mount_and_project"), \
             mock.patch.object(host, "_read_config", return_value=config), \
             mock.patch.object(host, "_read_state", return_value=(host.INITIAL_QUOTA_BYTES, [])), \
             mock.patch.object(host, "_read_write_reservations", return_value=[]), \
             mock.patch.object(host.os, "statvfs", return_value=fs), \
             mock.patch.object(host, "IMAGE_PATH", image_path), \
             mock.patch.object(host, "_project_quota", return_value=(2_000, 300_000_000_000)), \
             mock.patch.object(host, "_set_project_hard_limit") as set_limit:
            status = service.status()
        set_limit.assert_not_called()
        self.assertFalse(status["kernel_limit_matches_effective"])
        self.assertEqual(status["kernel_hard_limit_bytes"], 300_000_000_000)
        self.assertIsNone(status["effective_quota_bytes"])
        self.assertTrue(status["writes_blocked"])

    def test_status_does_not_feed_project_quota_limited_statvfs_back_into_capacity(self):
        service = host.QuotaService()
        image_path = mock.Mock()
        image_path.lstat.return_value = type("ImageStat", (), {"st_size": host.IMAGE_SIZE_BYTES, "st_blocks": host.IMAGE_SIZE_BYTES // 512})()
        # ext4 statvfs at the project root exposes its current hard quota, so
        # a full quota can appear to have no free filesystem blocks. The
        # backing HDD is the live source for the protected-headroom budget.
        outer_fs = type("StatVfs", (), {"f_bavail": 450_000_000_000, "f_frsize": 1, "f_blocks": 1_000_000_000_000})()
        config = {
            "protected_headroom_bytes": host.PROTECTED_HEADROOM_BYTES,
            "non_romandrive_reserved_growth_bytes": 5_000_000_000,
            "pending_unallocated_upload_reservations_bytes": 0,
            "operational_safety_margin_bytes": 10_000_000_000,
            "reservation_coverage_verified": True,
        }

        def statvfs(path):
            if path == host.OUTER_MOUNT_PATH:
                return outer_fs
            if path == host.PROJECT_ROOT:
                return type("QuotaLimitedStatVfs", (), {"f_bavail": 0, "f_frsize": 4096, "f_blocks": 7})()
            raise AssertionError(f"unexpected statvfs path: {path}")

        with mock.patch.object(host, "_exclusive_state_lock", return_value=nullcontext()), \
             mock.patch.object(host, "_verify_mount_and_project"), \
             mock.patch.object(host, "_read_config", return_value=config), \
             mock.patch.object(host, "_read_state", return_value=(host.INITIAL_QUOTA_BYTES, [])), \
             mock.patch.object(host, "_read_write_reservations", return_value=[{
                 "lease_id": "a" * 32,
                 "reserved_bytes": 20,
                 "consumed_bytes": 0,
                 "expires_at_unix": int(host.time.time()) + 60,
             }]), \
             mock.patch.object(host.os, "statvfs", side_effect=statvfs) as statvfs_call, \
             mock.patch.object(host, "IMAGE_PATH", image_path), \
             mock.patch.object(host, "_project_quota", return_value=(28_672, host.INITIAL_QUOTA_BYTES)):
            status = service.status()

        statvfs_call.assert_called_once_with(host.OUTER_MOUNT_PATH)
        self.assertEqual(status["filesystem_capacity_bytes"], host.PROJECT_VOLUME_CAPACITY_BYTES)
        self.assertEqual(status["filesystem_available_bytes"], host.PROJECT_VOLUME_CAPACITY_BYTES - 28_672)
        self.assertEqual(status["maximum_safe_total_quota_bytes"], 335_000_000_000 + 28_672 - 20)
        self.assertEqual(status["effective_quota_bytes"], host.INITIAL_QUOTA_BYTES)
        self.assertEqual(status["unreserved_write_capacity_bytes"], host.INITIAL_QUOTA_BYTES - 28_672 - 20)
        self.assertTrue(status["kernel_limit_matches_effective"])
        self.assertFalse(status["writes_blocked"])

    def test_root_guard_reconciles_an_unsafe_limit_downward(self):
        service = host.QuotaService()
        unsafe = {
            "kernel_hard_limit_bytes": 300_000_000_000,
            "expected_kernel_hard_limit_bytes": 2_048,
        }
        reconciled = {
            "kernel_hard_limit_bytes": 2_048,
            "expected_kernel_hard_limit_bytes": 2_048,
            "kernel_limit_matches_effective": True,
        }
        with mock.patch.object(host, "_exclusive_state_lock", return_value=nullcontext()), \
             mock.patch.object(service, "_status", side_effect=[unsafe, reconciled]), \
             mock.patch.object(host, "_set_project_hard_limit") as set_limit:
            result = service.reconcile_lower_limit()
        set_limit.assert_called_once_with(2_048)
        self.assertTrue(result["kernel_limit_matches_effective"])

    def test_status_never_raises_a_stricter_kernel_limit(self):
        service = host.QuotaService()
        image_path = mock.Mock()
        image_path.lstat.return_value = type("ImageStat", (), {"st_size": host.IMAGE_SIZE_BYTES, "st_blocks": host.IMAGE_SIZE_BYTES // 512})()
        fs = type("StatVfs", (), {"f_bavail": 100_000_000, "f_frsize": 4096, "f_blocks": 250_000_000})()
        config = {
            "protected_headroom_bytes": host.PROTECTED_HEADROOM_BYTES,
            "non_romandrive_reserved_growth_bytes": 0,
            "pending_unallocated_upload_reservations_bytes": 0,
            "operational_safety_margin_bytes": 0,
            "reservation_coverage_verified": True,
        }
        with mock.patch.object(host, "_exclusive_state_lock", return_value=nullcontext()), \
             mock.patch.object(host, "_verify_mount_and_project"), \
             mock.patch.object(host, "_read_config", return_value=config), \
             mock.patch.object(host, "_read_state", return_value=(host.INITIAL_QUOTA_BYTES, [])), \
             mock.patch.object(host, "_read_write_reservations", return_value=[]), \
             mock.patch.object(host.os, "statvfs", return_value=fs), \
             mock.patch.object(host, "IMAGE_PATH", image_path), \
             mock.patch.object(host, "_project_quota", return_value=(1_000, 1_024)), \
             mock.patch.object(host, "_set_project_hard_limit") as set_limit:
            status = service.status()
        set_limit.assert_not_called()
        self.assertFalse(status["kernel_limit_matches_effective"])
        self.assertTrue(status["writes_blocked"])

    def test_same_configured_value_can_clamp_a_stale_limit_without_reservations(self):
        service = host.QuotaService()
        current = {
            "configured_quota_bytes": host.INITIAL_QUOTA_BYTES,
            "kernel_limit_matches_effective": False,
            "reservation_coverage_verified": False,
            "project_usage_bytes": 2_000,
            "maximum_safe_total_quota_bytes": None,
            "maximum_safe_kernel_quota_bytes": 1_024,
            "kernel_hard_limit_bytes": host.INITIAL_QUOTA_BYTES,
            "history": [],
        }
        verified = {**current, "kernel_limit_matches_effective": True, "kernel_hard_limit_bytes": 2_048}
        with mock.patch.object(host, "_exclusive_state_lock", return_value=nullcontext()), \
             mock.patch.object(service, "_status", side_effect=[current, verified]), \
             mock.patch.object(host, "_set_project_hard_limit") as set_limit, \
             mock.patch.object(host, "_atomic_state_write") as write_state:
            result = service.set_configured_quota(host.INITIAL_QUOTA_BYTES)
        set_limit.assert_called_once_with(2_048)
        write_state.assert_called_once()
        self.assertTrue(result["kernel_limit_matches_effective"])


class BrokerServerTests(unittest.TestCase):
    def exchange(self, peer_uid, request):
        connection, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        service = mock.Mock()
        service.status.return_value = {"project_quota_active": True}
        service.reserve_write.return_value = {"lease_id": "0123456789abcdef0123456789abcdef", "reserved_bytes": 1024}
        service.reserve_all_write.return_value = {
            "lease_id": "0123456789abcdef0123456789abcdef",
            "reserved_bytes": 4096,
            "status": {"project_quota_active": True},
        }
        service.grow_write.return_value = {"lease_id": "0123456789abcdef0123456789abcdef", "reserved_bytes": 2048}
        service.consume_write.return_value = {"lease_id": "0123456789abcdef0123456789abcdef", "reserved_bytes": 1024, "consumed_bytes": 1024}
        service.release_write.return_value = {"released": True}
        service.renew_write.return_value = {"lease_renewed": True}
        try:
            peer.sendall(request)
            with mock.patch.object(server, "_peer_uid", return_value=peer_uid):
                server.handle_connection(connection, service)
            chunks = []
            while True:
                chunk = peer.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            return json.loads(b"".join(chunks)), service
        finally:
            peer.close()

    def test_peer_uid_is_read_from_kernel_socket_credentials(self):
        connection, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.assertEqual(server._peer_uid(connection), os.geteuid())
        finally:
            connection.close()
            peer.close()

    def test_rejects_peer_that_is_not_the_web_identity(self):
        connection, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        service = mock.Mock()
        try:
            peer.sendall(b'{"op":"status"}\n')
            with mock.patch.object(server, "_peer_uid", return_value=host.APP_UID + 1):
                server.handle_connection(connection, service)
            # Linux can reset the socket after the server closes with unread
            # request bytes. Either a reset or a short safe error is acceptable.
            try:
                response = peer.recv(4096)
            except ConnectionResetError:
                response = b""
            if response:
                self.assertFalse(json.loads(response)["ok"])
        finally:
            peer.close()
        service.status.assert_not_called()
        service.set_configured_quota.assert_not_called()

    def test_authorized_peer_can_request_only_allowlisted_status(self):
        payload, service = self.exchange(host.APP_UID, b'{"op":"status"}\n')
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], {"project_quota_active": True})
        service.status.assert_called_once_with()
        service.set_configured_quota.assert_not_called()

    def test_authorized_app_peer_can_request_fixed_write_admission_operations(self):
        payload, service = self.exchange(host.APP_UID, b'{"op":"reserve_write","reserved_bytes":1024}\n')
        self.assertTrue(payload["ok"])
        service.reserve_write.assert_called_once_with(1024)
        payload, service = self.exchange(host.APP_UID, b'{"op":"reserve_all_write"}\n')
        self.assertTrue(payload["ok"])
        service.reserve_all_write.assert_called_once_with()
        payload, service = self.exchange(host.APP_UID, b'{"op":"release_write","lease_id":"0123456789abcdef0123456789abcdef"}\n')
        self.assertTrue(payload["ok"])
        service.release_write.assert_called_once_with("0123456789abcdef0123456789abcdef")
        payload, service = self.exchange(host.APP_UID, b'{"op":"renew_write","lease_id":"0123456789abcdef0123456789abcdef"}\n')
        self.assertTrue(payload["ok"])
        service.renew_write.assert_called_once_with("0123456789abcdef0123456789abcdef")
        payload, service = self.exchange(host.APP_UID, b'{"op":"grow_write","lease_id":"0123456789abcdef0123456789abcdef","additional_bytes":1024}\n')
        self.assertTrue(payload["ok"])
        service.grow_write.assert_called_once_with("0123456789abcdef0123456789abcdef", 1024)
        payload, service = self.exchange(host.APP_UID, b'{"op":"consume_write","lease_id":"0123456789abcdef0123456789abcdef","consumed_bytes":1024}\n')
        self.assertTrue(payload["ok"])
        service.consume_write.assert_called_once_with("0123456789abcdef0123456789abcdef", 1024)

    def test_root_controller_cannot_change_write_admission_leases(self):
        for request in (
            b'{"op":"reserve_write","reserved_bytes":1024}\n',
            b'{"op":"release_write","lease_id":"0123456789abcdef0123456789abcdef"}\n',
            b'{"op":"renew_write","lease_id":"0123456789abcdef0123456789abcdef"}\n',
            b'{"op":"grow_write","lease_id":"0123456789abcdef0123456789abcdef","additional_bytes":1024}\n',
            b'{"op":"consume_write","lease_id":"0123456789abcdef0123456789abcdef","consumed_bytes":1024}\n',
        ):
            payload, service = self.exchange(0, request)
            self.assertFalse(payload["ok"])
            service.reserve_write.assert_not_called()
            service.release_write.assert_not_called()
            service.renew_write.assert_not_called()
            service.grow_write.assert_not_called()
            service.consume_write.assert_not_called()

    def test_root_controller_can_request_read_only_status(self):
        payload, service = self.exchange(0, b'{"op":"status"}\n')
        self.assertTrue(payload["ok"])
        service.status.assert_called_once_with()
        service.set_configured_quota.assert_not_called()

    def test_root_controller_cannot_dispatch_quota_changes_through_broker(self):
        payload, service = self.exchange(0, b'{"op":"set_quota","configured_bytes":300000000000}\n')
        self.assertFalse(payload["ok"])
        service.status.assert_not_called()
        service.set_configured_quota.assert_not_called()

    def test_authorized_peer_cannot_dispatch_malformed_operation(self):
        payload, service = self.exchange(host.APP_UID, b'{"op":"shell","command":"id"}\n')
        self.assertFalse(payload["ok"])
        service.status.assert_not_called()
        service.set_configured_quota.assert_not_called()


if __name__ == "__main__":
    unittest.main()
