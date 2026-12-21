from __future__ import annotations

import copy
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "tesda_tools_collector", ROOT / "deploy" / "monitoring" / "collect_tesda_tools.py"
)
collector = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(collector)

from deploy.monitoring import provision_grafana_alerts as alert_provisioner
from deploy.monitoring.provision_grafana_alerts import desired_rules


class TesdaToolsMonitoringTests(unittest.TestCase):
    def test_collector_parses_only_bounded_metrics_and_docker_sizes(self):
        payload = b"""# TYPE tesda_tools_database_up gauge
tesda_tools_database_up 1
unrelated_metric 99
tesda_tools_job_failures_recent 0
"""
        self.assertEqual(
            collector.parse_application_metrics(payload),
            [
                "tesda_tools_database_up 1",
                "tesda_tools_job_failures_recent 0",
            ],
        )
        self.assertEqual(collector.parse_size("1.5GiB"), int(1.5 * 1024**3))
        self.assertEqual(collector.parse_size("bad"), 0)
        self.assertRegex("roman-platform-tesda-tools-backend-blue-0123456789ab", collector.CONTAINER_RE)
        self.assertIsNone(collector.CONTAINER_RE.fullmatch("roman-platform-tesda-tools-backend-blue-latest"))


    def test_tesda_owned_alert_rule_is_idempotently_accepted(self):
        desired = next(
            item
            for item in desired_rules("roman-platform-alerts", include_tesda_tools=True)
            if item["metadata"]["name"] == "tesda-tools-component-down"
        )
        current = copy.deepcopy(desired)
        with patch.object(alert_provisioner, "api_request", return_value=current) as request:
            self.assertFalse(alert_provisioner._upsert_rule("unused", desired))
        request.assert_called_once()

    def test_tesda_alerts_use_existing_telegram_folder_without_other_app_rules(self):
        rules = desired_rules("roman-platform-alerts", include_tesda_tools=True)
        names = {item["metadata"]["name"] for item in rules}
        self.assertTrue(
            {
                "tesda-tools-component-down",
                "tesda-tools-database-down",
                "tesda-tools-r2-down",
                "tesda-tools-job-failures",
                "tesda-tools-http-5xx-rate",
            }.issubset(names)
        )
        self.assertNotIn("romanlms-production-component-down", names)
        self.assertNotIn("romanlms-phase6-component-down", names)

    def test_romandrive_alerts_cover_quota_space_headroom_and_private_health(self):
        rules = desired_rules("roman-platform-alerts", include_romandrive=True)
        romandrive = {item["metadata"]["name"]: item for item in rules if item["spec"]["labels"].get("component") == "romandrive"}
        self.assertTrue({
            "romandrive-collector-missing",
            "romandrive-application-down",
            "romandrive-upload-bandwidth-guard-inactive",
            "romandrive-quota-broker-down",
            "romandrive-quota-inactive",
            "romandrive-write-admission-blocked",
            "romandrive-hdd-space-150gb",
            "romandrive-hdd-space-120gb",
            "romandrive-hdd-headroom-critical",
            "romandrive-quota-usage-80-percent",
            "romandrive-quota-usage-90-percent",
            "romandrive-quota-usage-95-percent",
        }.issubset(romandrive))
        self.assertEqual(romandrive["romandrive-hdd-headroom-critical"]["spec"]["for"], "0s")
        self.assertIn(
            "romandrive_upload_bandwidth_guard_active == 0",
            romandrive["romandrive-upload-bandwidth-guard-inactive"]["spec"]["expressions"]["A"]["model"]["expr"],
        )
        self.assertEqual(romandrive["romandrive-collector-missing"]["spec"]["noDataState"], "Alerting")
        self.assertNotIn("romandrive-quota-broker-down", {item["metadata"]["name"] for item in desired_rules("roman-platform-alerts")})

    def test_romandrive_dashboard_is_private_and_contains_only_summary_metrics(self):
        dashboard = alert_provisioner.desired_romandrive_dashboard()
        self.assertEqual(dashboard["uid"], alert_provisioner.ROMANDRIVE_DASHBOARD_UID)
        expressions = [target["expr"] for panel in dashboard["panels"] for target in panel["targets"]]
        self.assertIn("romandrive_project_usage_bytes", "\n".join(expressions))
        self.assertIn("romandrive_upload_bandwidth_guard_active", "\n".join(expressions))
        self.assertIn('mountpoint="/srv/data"', "\n".join(expressions))
        self.assertFalse(any("filename" in expression or "device_id" in expression for expression in expressions))
