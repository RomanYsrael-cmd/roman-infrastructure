from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from adapter import BackupAdapter, BackupError, Paths, _repository_is_remote


class BackupAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="romandrive-backup-test-")
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.data = self.root / "data"
        (self.data / "data").mkdir(parents=True)
        (self.data / "work").mkdir()
        self.config_root = self.root / "config"
        self.config_root.mkdir()
        (self.data / "data" / "sample.bin").write_bytes(b"synthetic roman drive media fixture\n")
        (self.config_root / "config.php").write_text("<?php return ['fixture' => true];\n", encoding="utf-8")
        self.config = self.root / "backup.json"
        self.credentials = self.root / "credentials.json"
        self.password = self.root / "restic-password"
        configured_restic = os.environ.get("ROMANDRIVE_TEST_RESTIC")
        self.restic_binary = Path(configured_restic) if configured_restic else self.root / "unused-restic-fixture"
        if not configured_restic:
            self.restic_binary.write_text("synthetic unit-test executable placeholder\n", encoding="utf-8")
        self.write_config(str(self.repo), off_host=True)
        self.credentials.write_text("{}\n", encoding="utf-8")
        self.password.write_text("synthetic-test-password-not-for-production\n", encoding="utf-8")
        for path in (self.config, self.credentials, self.password):
            os.chmod(path, 0o600)
        for path in (self.config, self.credentials, self.password, self.restic_binary):
            self.assertTrue(path.exists(), f"test dependency unavailable: {path}")
        self.paths = Paths(
            config=self.config,
            credentials=self.credentials,
            password=self.password,
            restic=self.restic_binary,
            data=self.data,
            config_root=self.config_root,
            state=self.root / "state.json",
            work=self.root / "work",
            app_lock=self.root / "romandrive.lock",
        )
        self.adapter = BackupAdapter(
            self.paths,
            require_root=False,
            verify_mount=False,
            allow_local_repository_for_test=True,
        )

    def tearDown(self):
        self.temp.cleanup()

    def write_config(self, repository: str, *, off_host: bool):
        self.config.write_text(
            json.dumps({"version": 1, "repository": repository, "off_host": off_host, "retention_days": 30}) + "\n",
            encoding="utf-8",
        )

    def run_restic(self, *args: str):
        result = subprocess.run(
            [str(self.restic_binary), "--no-cache", *args],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={
                "PATH": os.environ.get("PATH", ""),
                "RESTIC_REPOSITORY": str(self.repo),
                "RESTIC_PASSWORD_FILE": str(self.password),
                "LANG": "C.UTF-8",
            },
            timeout=60,
        )
        if result.returncode != 0:
            self.fail(f"Disposable Restic operation failed: {result.stderr.decode('utf-8', 'replace')}")
        return result

    def test_remote_repository_policy_rejects_local_and_plaintext_targets(self):
        self.assertTrue(_repository_is_remote("s3:https://s3.example.invalid/roman-drive/repo"))
        self.assertTrue(_repository_is_remote("rest:https://backup.example.invalid/roman-drive"))
        for value in (
            "file:/srv/backups/romandrive",
            "rest:http://backup.example.invalid/repository",
            "rest:https://localhost/repository",
            "rest:https://10.0.0.7/repository",
            "s3:https://user:password@s3.example.invalid/bucket/repo",
            "rclone:remote:romandrive",
            "../repository",
        ):
            with self.subTest(value=value):
                self.assertFalse(_repository_is_remote(value))

    def test_configuration_rejects_unapproved_or_unsafe_credentials(self):
        self.write_config("rest:https://backup.example.invalid/roman-drive", off_host=False)
        with self.assertRaises(BackupError):
            self.adapter._load_configuration()
        self.write_config("rest:https://backup.example.invalid/roman-drive", off_host=True)
        self.credentials.write_text(json.dumps({"RESTIC_REPOSITORY": "file:/other/path"}), encoding="utf-8")
        with self.assertRaises(BackupError):
            self.adapter._load_configuration()

    def test_missing_production_destination_fails_closed(self):
        self.write_config("", off_host=True)
        with self.assertRaises(BackupError):
            self.adapter._load_configuration()

    def test_host_command_allowlists_reject_unapproved_operations(self):
        with self.assertRaises(BackupError):
            self.adapter._run(["/usr/bin/docker", "run", "--privileged", "image"])
        with self.assertRaises(BackupError):
            self.adapter._run(["/usr/bin/systemctl", "stop", "nginx.service"])
        with self.assertRaises(BackupError):
            self.adapter._run([str(self.restic_binary), "--no-cache", "init"])

    def test_restic_backup_has_no_transfer_throttle_configuration(self):
        calls = []

        def fake_runner(arguments, **kwargs):
            calls.append(arguments)
            return subprocess.CompletedProcess(arguments, 0, b"[]", b"")

        adapter = BackupAdapter(
            self.paths,
            runner=fake_runner,
            require_root=False,
            verify_mount=False,
            allow_local_repository_for_test=True,
        )
        _, _, env = adapter._load_configuration()
        self.assertEqual(env["RESTIC_READ_CONCURRENCY"], "1")
        adapter._restic(["check"], env)
        self.assertNotIn("transfer_limit_kib", env)
        self.assertNotIn("--limit-upload", calls[0])
        self.assertNotIn("--limit-download", calls[0])
        legacy = {"version": 1, "repository": str(self.repo), "off_host": True, "retention_days": 30, "transfer_limit_kib": 3900}
        self.config.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        _, _, legacy_env = adapter._load_configuration()
        adapter._restic(["check"], legacy_env)
        self.assertNotIn("transfer_limit_kib", legacy_env)
        self.assertNotIn("--limit-upload", calls[1])
        self.assertNotIn("--limit-download", calls[1])
        self.assertEqual(
            calls[0][1:8],
            ["--no-cache", "check"],
        )

    @unittest.skipUnless(os.environ.get("ROMANDRIVE_TEST_RESTIC"), "pinned Restic integration binary is supplied in CI")
    def test_encrypted_snapshot_roundtrip_with_local_disposable_restic_repository(self):
        self.run_restic("init")
        fixture_secret = b"ROMANDRIVE_PRIVATE_FIXTURE_CONTENT_9f4668fc"
        (self.data / "data" / "photo-fixture.bin").write_bytes(fixture_secret)
        dump_dir = self.root / "backup-input"
        dump_dir.mkdir()
        dump = dump_dir / "database.dump"
        dump.write_bytes(b"PGDMP" + b"synthetic database fixture payload")
        commit = "a" * 40
        result = self.adapter._snapshot_sources(commit, dump, self.adapter._load_configuration()[2])
        self.assertRegex(result["snapshot_id"], r"^[0-9a-f]{8,64}$")
        self.assertRegex(result["snapshot_sha256"], r"^[0-9a-f]{64}$")

        repository_bytes = b"".join(path.read_bytes() for path in self.repo.rglob("*") if path.is_file())
        self.assertNotIn(fixture_secret, repository_bytes)
        self.assertNotIn(b"synthetic database fixture payload", repository_bytes)

        restored = self.root / "restored"
        restored.mkdir()
        self.run_restic("restore", result["snapshot_id"], "--target", str(restored))
        restored_media = restored / str(self.data).lstrip("/\\") / "data" / "photo-fixture.bin"
        self.assertEqual(restored_media.read_bytes(), fixture_secret)
        restored_dump = restored / str(dump.parent).lstrip("/\\") / "database.dump"
        self.assertEqual(hashlib.sha256(restored_dump.read_bytes()).digest(), hashlib.sha256(dump.read_bytes()).digest())


if __name__ == "__main__":
    unittest.main(verbosity=2)
