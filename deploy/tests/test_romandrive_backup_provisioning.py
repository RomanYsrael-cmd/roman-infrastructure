from __future__ import annotations

import hashlib
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "deploy" / "romandrive-backup"


class RomanDriveBackupProvisioningTests(unittest.TestCase):
    def test_installed_artifacts_match_the_root_verified_checksum_manifest(self):
        expected = {}
        for line in (PACKAGE / "SHA256SUMS").read_text(encoding="ascii").splitlines():
            digest, relative = line.split(maxsplit=1)
            expected[relative.strip()] = digest
        self.assertEqual(
            set(expected),
            {
                "adapter.py",
                "backup.example.json",
                "systemd/roman-platform-romandrive-backup.service",
                "systemd/roman-platform-romandrive-backup.timer",
            },
        )
        for relative, digest in expected.items():
            with self.subTest(path=relative):
                actual = hashlib.sha256((PACKAGE / relative).read_bytes()).hexdigest()
                self.assertEqual(actual, digest)

    def test_installation_and_timer_activation_are_separate_opt_in_steps(self):
        playbook = (ROOT / "deploy" / "ansible" / "install.yml").read_text(encoding="utf-8")
        self.assertRegex(playbook, r"install_romandrive_backup_adapter:\s*false")
        self.assertRegex(playbook, r"activate_romandrive_backup_timer:\s*false")
        self.assertIn("not (activate_romandrive_backup_timer | bool) or (install_romandrive_backup_adapter | bool)", playbook)
        self.assertIn("Verify RomanDrive encrypted backup destination before timer activation", playbook)
        self.assertIn("preflight", playbook)
        self.assertIn("enabled: true", playbook)
        self.assertIn("when: activate_romandrive_backup_timer | bool", playbook)

    def test_service_is_fixed_scope_and_does_not_receive_secrets_as_arguments(self):
        service = (PACKAGE / "systemd" / "roman-platform-romandrive-backup.service").read_text(encoding="utf-8")
        self.assertIn("/usr/bin/python3 -I /usr/local/libexec/roman-platform/romandrive-backup scheduled-snapshot", service)
        self.assertIn("ProtectSystem=strict", service)
        self.assertIn("NoNewPrivileges=yes", service)
        self.assertIn("RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6", service)
        self.assertNotRegex(service, r"(?i)(password|token|secret)=")
        adapter = (PACKAGE / "adapter.py").read_text(encoding="utf-8")
        self.assertIn("/srv/data/romandrive", adapter)
        self.assertIn("roman-platform-romandrive-postgres", adapter)
        self.assertIn("no path, container, shell-command, or repository override", (PACKAGE / "README.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
