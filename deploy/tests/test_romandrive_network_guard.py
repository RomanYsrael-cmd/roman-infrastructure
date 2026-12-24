from __future__ import annotations

import unittest
from pathlib import Path

from deploy.controller import roman_deploy as deploy


class RomanDriveNoThrottleTests(unittest.TestCase):
    def test_managed_private_route_has_no_rate_connection_or_bandwidth_caps(self):
        app = {
            "deployment_profile": "stateful-web",
            "nginx_site": {
                "site_file": str(deploy.ROMANDRIVE_NGINX_SITE_FILE),
                "listen_address": "127.0.0.1",
                "listen_port": 18110,
            },
            "route_file": str(deploy.ROMANDRIVE_ROUTE_FILE),
        }
        site = deploy._stateful_web_site_content(app)
        self.assertIn("listen 127.0.0.1:18110;", site)
        for directive in ("limit_req", "limit_conn", "limit_rate", "burst="):
            self.assertNotIn(directive, site)

    def test_quota_guard_keeps_storage_reconciliation_without_network_capability(self):
        root = Path(__file__).resolve().parents[1]
        unit = (root / "romandrive-quota" / "systemd" / "romandrive-quota-guard.service").read_text(encoding="utf-8")
        self.assertIn("ExecStart=/usr/bin/python3 -m romandrive_quota.guard", unit)
        self.assertNotIn("ExecStartPost=", unit)
        self.assertNotIn("CAP_NET_ADMIN", unit)
        self.assertNotIn("AF_NETLINK", unit)

    def test_ansible_does_not_install_or_start_a_roman_drive_network_guard(self):
        root = Path(__file__).resolve().parents[1]
        playbook = (root / "ansible" / "install.yml").read_text(encoding="utf-8")
        self.assertNotIn("install_romandrive_network_guard", playbook)
        self.assertNotIn("romandrive-network-guard.py", playbook)


if __name__ == "__main__":
    unittest.main()
