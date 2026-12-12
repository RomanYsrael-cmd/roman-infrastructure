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
