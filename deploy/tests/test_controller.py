import contextlib
import base64
import copy
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import yaml
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "controller"))
sys.path.insert(0, str(ROOT / "deploy" / "monitoring"))
sys.path.insert(0, str(ROOT / "app" / "smoke"))

import roman_deploy as deploy
import provision_grafana_alerts as grafana_alerts
import collect_romanlms_production as production_metrics
import server as smoke_server


CONFIG = json.loads((ROOT / "platform" / "applications.json").read_text(encoding="utf-8"))
SHA = "a" * 40
WORKFLOW_SHA = "b" * 40
DIGEST = "c" * 64
GITHUB_APP_TOKEN_SAMPLE = (
    "ghs_123456789_eyJhbGciOiJSUzI1NiJ9."
    "eyJzdWIiOiJhcHA6MTIzNDU2Nzg5In0.signature_part-with-hyphen"
)
APP = dict(CONFIG["applications"]["platform-smoke"], allowed_platform_shas=[WORKFLOW_SHA])
CONFIG["applications"]["platform-smoke"] = APP


class WorkflowContractTests(unittest.TestCase):
    def test_roman_drive_authorization_and_build_reuse_registered_windows_runner(self):
        workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "deploy-application.yml").read_text(encoding="utf-8"))
        text = (ROOT / ".github" / "workflows" / "deploy-application.yml").read_text(encoding="utf-8")
        expected = '["self-hosted","Windows","X64","romandrive-ci"]'
        self.assertEqual(text.count(expected), 2)
        self.assertNotIn("romandrive-ci-linux", text)
        for job in ("authorize-release", "build-release"):
            self.assertEqual(workflow["jobs"][job]["defaults"]["run"]["shell"], "bash")
        self.assertEqual(text.count("Add the installed Git Bash to the Windows job path"), 2)
        self.assertIn("python_command=/d/Apps/Python314/python.exe", text)
        self.assertIn('if [[ "$RUNNER_OS" == "Windows" ]]', text)
        build_scripts = [step.get("run", "") for step in workflow["jobs"]["build-release"]["steps"]]
        self.assertTrue(any("build_release.py" in script for script in build_scripts))

    def test_server_requires_latest_exact_commit_ci_to_pass(self):
        app = dict(APP, required_ci_workflow_file="ci.yml")
        good = {"id": 10, "run_attempt": 1, "head_sha": SHA, "head_branch": "main", "event": "push", "status": "completed", "conclusion": "success", "actor": {"login": "RomanYsrael-cmd"}}
        with mock.patch.object(deploy, "github_json", return_value={"workflow_runs": [good]}):
            deploy.verify_required_ci(request(), app)
        failed = {**good, "id": 11, "conclusion": "failure"}
        with mock.patch.object(deploy, "github_json", return_value={"workflow_runs": [failed, good]}):
            with self.assertRaisesRegex(deploy.DeploymentError, "latest required CI"):
                deploy.verify_required_ci(request(), app)
        with mock.patch.object(deploy, "github_json", return_value={"workflow_runs": [{**good, "actor": {"login": "other"}}]}):
            with self.assertRaisesRegex(deploy.DeploymentError, "authorized actor"):
                deploy.verify_required_ci(request(), app)

    def test_automatic_production_release_requires_a_positive_production_safety_classification(self):
        app = dict(CONFIG["applications"]["romanlms-production"])
        value = request(
            operation="deploy-stack",
            app_id="romanlms-production",
            commit_sha=SHA,
            release={
                "mode": "automatic",
                "trigger_run_id": "67890",
                "trigger_run_attempt": "2",
            },
        )
        with mock.patch.object(deploy, "verify_ci_release", return_value={"productionChange": False}):
            with self.assertRaisesRegex(deploy.DeploymentError, "no production application changes"):
                deploy.verify_required_ci(value, app)

    def test_private_release_requires_owner_manual_main_and_successful_ci(self):
        workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "romanlms-private-deploy.yml").read_text(encoding="utf-8"))
        text = (ROOT / ".github" / "workflows" / "romanlms-private-deploy.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_call", workflow.get("on", workflow.get(True, {})))
        self.assertEqual(workflow["jobs"]["delegate-registered-release"]["uses"], "./.github/workflows/deploy-application.yml")
        for required in ("github.actor == 'RomanYsrael-cmd'", "github.event_name == 'workflow_dispatch'",
                         "github.ref == 'refs/heads/main'", "DEPLOY PRIVATE ROMANLMS",
                         "ROLLBACK PRIVATE ROMANLMS", "inputs.source_sha == github.event.workflow_run.head_sha",
                         "inputs.trigger_run_attempt == format('{0}', github.event.workflow_run.run_attempt)"):
            self.assertIn(required, text)

    def test_private_release_publishes_with_buildkit_and_verifies_immutable_digest(self):
        adapter = (ROOT / ".github" / "workflows" / "romanlms-private-deploy.yml").read_text(encoding="utf-8")
        generic = (ROOT / ".github" / "workflows" / "deploy-application.yml").read_text(encoding="utf-8")
        self.assertIn("uses: ./.github/workflows/deploy-application.yml", adapter)
        self.assertIn("build_release.py", generic)
        self.assertIn("--provenance=mode=max", (ROOT / "deploy" / "scripts" / "build_release.py").read_text(encoding="utf-8"))
        self.assertIn("containerimage.digest", (ROOT / "deploy" / "scripts" / "build_release.py").read_text(encoding="utf-8"))
        self.assertIn("--platform-sha \"$PLATFORM_REF\"", generic)

    def test_server_handoff_uses_a_read_only_token_after_prebuild_ci_proof(self):
        adapter = yaml.safe_load((ROOT / ".github" / "workflows" / "romanlms-private-deploy.yml").read_text(encoding="utf-8"))
        generic = yaml.safe_load((ROOT / ".github" / "workflows" / "deploy-application.yml").read_text(encoding="utf-8"))
        delegated = adapter["jobs"]["delegate-registered-release"]
        self.assertEqual(delegated["permissions"]["id-token"], "write")
        self.assertEqual(delegated["permissions"]["packages"], "write")
        self.assertEqual(generic["jobs"]["authorize-release"]["permissions"]["actions"], "read")
        self.assertEqual(generic["jobs"]["build-release"]["permissions"]["packages"], "write")
        self.assertEqual(generic["jobs"]["build-release"].get("needs"), ["authorize-release"])
        self.assertIn("needs.build-release.result == 'success'", generic["jobs"]["submit-release"]["if"])
        self.assertEqual(generic["jobs"]["submit-release"]["permissions"]["packages"], "read")
        self.assertEqual(generic["jobs"]["submit-release"]["permissions"]["id-token"], "write")

    def test_ansible_installs_the_ci_proof_module_as_root_owned_controller_code(self):
        install = (ROOT / "deploy" / "ansible" / "install.yml").read_text(encoding="utf-8")
        for required in (
            "deploy/controller/romanlms_ci_gate.py",
            "deploy/controller/application_registry.py",
            "deploy/controller/forward_migration_plan.py",
            "deploy/controller/oidc_provenance.py",
            "tasks/validate-registered-route.yml",
            "templates/registered-application-site.conf.j2",
            "/controller/romanlms_ci_gate.py",
            "owner: root",
            "group: root",
            'mode: "0644"',
        ):
            self.assertIn(required, install)
        playbook = yaml.load(install, Loader=yaml.BaseLoader)
        tasks = {task["name"]: task for task in playbook[0]["tasks"] if isinstance(task, dict) and task.get("name")}
        for task_name in (
            "Install the Python controller",
            "Install the universal application registry validator",
            "Install the release-scoped Flyway migration planner",
            "Install GitHub OIDC release provenance verifier",
            "Install the RomanLMS CI release verifier",
            "Install the server allowlist",
        ):
            with self.subTest(task=task_name):
                self.assertEqual(tasks[task_name]["ansible.builtin.copy"].get("backup"), "true")
        for task_name in (
            "Validate existing files and listeners for registered application routes",
            "Create a closed include for each registered application route",
            "Install Nginx virtual hosts for registered application routes",
        ):
            self.assertIn(task_name, tasks)

    def test_generic_deployment_workflow_uses_registered_builds_and_scoped_ssh_release(self):
        workflow_text = (ROOT / ".github" / "workflows" / "deploy-application.yml").read_text(encoding="utf-8")
        workflow = yaml.safe_load(workflow_text)
        self.assertIn("workflow_call", workflow.get("on", workflow.get(True, {})))
        self.assertIn("verify_release_request.py", workflow_text)
        self.assertIn("build_release.py", workflow_text)
        self.assertIn("id-token: write", workflow_text)
        self.assertIn("ACTIONS_ID_TOKEN_REQUEST_URL", workflow_text)
        self.assertIn("roman-deploy@100.67.102.11", workflow_text)
        self.assertNotIn("sudo ", workflow_text.lower())
        self.assertIn("needs.authorize-release.result == 'success'", workflow_text)
        self.assertIn("needs.build-release.result == 'success'", workflow_text)
        self.assertIn("inputs.operation", workflow_text)
        workflow_call = workflow.get("on", workflow.get(True, {})).get("workflow_call", {})
        self.assertIn("platform_ref", workflow_call["inputs"])
        self.assertIn("registry_ref: ${{ steps.registry-snapshot.outputs.registry_ref }}", workflow_text)
        self.assertIn("id: registry-snapshot", workflow_text)
        self.assertIn("path: registry", workflow_text)
        self.assertIn("path: platform", workflow_text)
        self.assertIn("--platform-sha \"$PLATFORM_REF\"", workflow_text)

    def test_ssh_credentials_are_written_under_a_protected_runner_identity_directory(self):
        workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "deploy-application.yml").read_text(encoding="utf-8"))
        script = workflow["jobs"]["submit-release"]["steps"][0]["run"]
        self.assertIn("[Security.Principal.WindowsIdentity]::GetCurrent().User", script)
        self.assertIn("$acl.SetAccessRuleProtection($true, $false)", script)
        self.assertIn("[Security.AccessControl.FileSystemAccessRule]::new($sid", script)
        self.assertNotIn("$env:USERNAME", script)
        self.assertLess(script.index("[IO.FileSystemAclExtensions]::Create"), script.index("WriteAllText($key"))
        self.assertIn("foreach ($path in @($key, $knownHosts, $credentialDir))", script)

    def test_build_only_workflow_has_no_server_credentials_and_uploads_a_registered_artifact(self):
        workflow_text = (ROOT / ".github" / "workflows" / "build-application.yml").read_text(encoding="utf-8")
        workflow = yaml.safe_load(workflow_text)
        self.assertIn("build_artifact.py", workflow_text)
        self.assertIn("verify_release_request.py", workflow_text)
        self.assertIn("actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02", workflow_text)
        self.assertNotIn("ROMAN_PLATFORM_SSH_PRIVATE_KEY", workflow_text)
        self.assertNotIn("id-token: write", workflow_text)
        self.assertNotIn("packages: write", workflow_text)
        self.assertEqual(workflow["jobs"]["build-and-package"]["permissions"], {"contents": "read"})
        self.assertIn("inputs.app_id", workflow_text)

    def test_production_profile_is_manual_owner_only_and_server_policy_scoped(self):
        workflow = (ROOT / ".github" / "workflows" / "romanlms-private-deploy.yml").read_text(encoding="utf-8")
        for required in (
            "github.actor == 'RomanYsrael-cmd'",
            "github.event_name == 'workflow_dispatch'",
            "github.ref == 'refs/heads/main'",
            "pull-requests: read",
            "packages: write",
            "id-token: write",
            "uses: ./.github/workflows/deploy-application.yml",
        ):
            self.assertIn(required, workflow)
        self.assertIn("inputs.app_id == 'romanlms-production'", workflow)
        self.assertIn("inputs.confirmation == 'DEPLOY ROMANLMS PRODUCTION'", workflow)
        self.assertIn("inputs.confirmation == 'ROLLBACK ROMANLMS PRODUCTION'", workflow)
        self.assertIn("inputs.confirmation == 'REFRESH ROMANLMS RUNTIME CONFIGURATION'", workflow)

    def test_expected_unhealthy_rejection_resets_powershell_exit_code(self):
        workflow = (ROOT / ".github" / "workflows" / "romanlms-smoke-deploy.yml").read_text(encoding="utf-8")
        self.assertIn("inputs.operation == 'unhealthy-test' && inputs.confirmation == 'TEST UNHEALTHY SMOKE'", workflow)
        self.assertIn("'TEST UNHEALTHY PLATFORM SMOKE'", workflow)
        self.assertIn("'ROLLBACK PLATFORM SMOKE'", workflow)
        self.assertIn("uses: ./.github/workflows/deploy-application.yml", workflow)


class RetainedReleaseContainerTests(unittest.TestCase):
    def test_matches_the_retained_container_name_and_labels(self):
        name = deploy._container_name(APP, "blue", SHA)
        release = {"slot": "blue", "commit_sha": SHA, "container": name}
        result = subprocess.CompletedProcess(
            args=["docker", "inspect"],
            returncode=0,
            stdout=f"/{name}|platform-smoke|blue\n",
            stderr="",
        )
        with mock.patch.object(deploy, "run_command", return_value=result) as run:
            self.assertTrue(deploy._release_container_available(APP, release))
        self.assertEqual(run.call_args.args[0][-1], name)

    def test_rejects_wrong_container_identity_without_running_docker(self):
        release = {"slot": "blue", "commit_sha": SHA, "container": "--help"}
        with mock.patch.object(deploy, "run_command") as run:
            self.assertFalse(deploy._release_container_available(APP, release))
        run.assert_not_called()

    def test_rejects_container_with_wrong_slot_label(self):
        name = deploy._container_name(APP, "blue", SHA)
        release = {"slot": "blue", "commit_sha": SHA, "container": name}
        result = subprocess.CompletedProcess(
            args=["docker", "inspect"],
            returncode=0,
            stdout=f"/{name}|platform-smoke|green\n",
            stderr="",
        )
        with mock.patch.object(deploy, "run_command", return_value=result):
            self.assertFalse(deploy._release_container_available(APP, release))


def request(**overrides):
    value = {
        "operation": "deploy",
        "app_id": "platform-smoke",
        "repository": "RomanYsrael-cmd/roman-lms",
        "branch": "main",
        "commit_sha": SHA,
        "workflow_sha": WORKFLOW_SHA,
        "platform_sha": WORKFLOW_SHA,
        "environment": "production",
        "strategy": "blue-green",
        "image": f"{APP['image_namespace']}@sha256:{DIGEST}",
        "github_token": GITHUB_APP_TOKEN_SAMPLE,
        "registry_token": GITHUB_APP_TOKEN_SAMPLE,
        "release": {"run_id": "12345", "run_attempt": "1", "actor": "RomanYsrael-cmd"},
    }
    value.update(overrides)
    if value["operation"] in deploy.PROVENANCE_OPERATIONS:
        registered = CONFIG["applications"].get(value["app_id"], APP)
        value["build_spec_sha256"] = deploy._canonical_json_sha256(registered["build"])
        value["provenance_token"] = "e30.e30.c2ln"
    return value


class RequestValidationTests(unittest.TestCase):
    def test_accepts_full_digest_and_complete_metadata(self):
        app, value = deploy.validate_request(request(), CONFIG)
        self.assertEqual(app["app_id"], "platform-smoke")
        self.assertEqual(value["commit_sha"], SHA)

    def test_schema_reconciliation_cannot_be_requested_or_supplied_by_a_workflow(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "unsupported fields or operation"):
            deploy.validate_request(request(operation="schema-reconciliation"), CONFIG)
        with self.assertRaisesRegex(deploy.DeploymentError, "unsupported fields or operation"):
            deploy.validate_request(request(schema_compatibility_evidence=[]), CONFIG)
        with self.assertRaisesRegex(deploy.DeploymentError, "unsupported fields or operation"):
            deploy.validate_request(request(**{deploy.VERIFIED_PROVENANCE_REQUEST_KEY: "0" * 64}), CONFIG)

    def test_rejects_header_injection_in_github_token(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "GitHub token"):
            deploy.validate_request(request(github_token=GITHUB_APP_TOKEN_SAMPLE + "\r\nInjected: yes"), CONFIG)

    def test_rejects_non_allowlisted_repository(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "Repository is not authorized"):
            deploy.validate_request(request(repository="attacker/fork"), CONFIG)

    def test_rejects_non_production_branch(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "production branch"):
            deploy.validate_request(request(branch="feature/try"), CONFIG)

    def test_rejects_mutable_image_tag(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "immutable digest"):
            deploy.validate_request(request(image=APP["image_namespace"] + ":latest"), CONFIG)

    def test_rejects_wrong_image_namespace(self):
        image = f"ghcr.io/attacker/other@sha256:{DIGEST}"
        with self.assertRaisesRegex(deploy.DeploymentError, "allowlisted GHCR package"):
            deploy.validate_request(request(image=image), CONFIG)

    def test_rejects_arbitrary_commands_and_paths(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "unsupported fields"):
            deploy.validate_request(request(command="sh -c id", compose_file="/tmp/evil.yml"), CONFIG)

    def test_rejects_missing_release_metadata(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "approved release metadata"):
            deploy.validate_request(request(release={"run_id": "12345"}), CONFIG)

    def test_automatic_production_release_requires_server_enablement_and_exact_trigger_metadata(self):
        production = json.loads(json.dumps(CONFIG["applications"]["romanlms-production"]))
        production["allowed_platform_shas"].append(WORKFLOW_SHA)
        production["automatic_release_enabled"] = True
        config = {"applications": {"romanlms-production": production}}
        value = request(
            operation="deploy-stack",
            app_id="romanlms-production",
            environment="production",
            migration_image=f"{production['migration_image_namespace']}@sha256:{DIGEST}",
            images={
                name: f"{component['image_namespace']}@sha256:{DIGEST}"
                for name, component in production["components"].items()
            },
            release={
                "run_id": "12345",
                "run_attempt": "1",
                "actor": "RomanYsrael-cmd",
                "mode": "automatic",
                "trigger_run_id": "67890",
                "trigger_run_attempt": "1",
            },
        )
        value["build_spec_sha256"] = deploy._canonical_json_sha256(production["build"])
        value.pop("image")
        with self.assertRaisesRegex(deploy.DeploymentError, "Automatic release is not enabled"):
            disabled = json.loads(json.dumps(production))
            disabled["automatic_release_enabled"] = False
            deploy.validate_request(value, {"applications": {"romanlms-production": disabled}})
        app, accepted = deploy.validate_request(value, config)
        self.assertEqual(app["app_id"], "romanlms-production")
        self.assertEqual(accepted["release"]["trigger_run_id"], "67890")

    def test_manual_release_cannot_smuggle_automatic_ci_trigger_metadata(self):
        value = request()
        value["release"] = {
            **value["release"],
            "mode": "manual",
            "trigger_run_id": "67890",
            "trigger_run_attempt": "1",
        }
        with self.assertRaisesRegex(deploy.DeploymentError, "Manual releases cannot include"):
            deploy.validate_request(value, CONFIG)

    def test_rejects_short_or_non_hex_commit(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "full 40-character"):
            deploy.validate_request(request(commit_sha="deadbeef"), CONFIG)

    def test_rejects_unapproved_reusable_workflow_commit(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "not on the server allowlist"):
            deploy.validate_request(request(platform_sha="d" * 40), CONFIG)

    def test_rollback_does_not_accept_image_override(self):
        value = request(operation="rollback")
        value["image"] = f"{APP['image_namespace']}@sha256:{DIGEST}"
        with self.assertRaisesRegex(deploy.DeploymentError, "unsupported fields"):
            deploy.validate_request(value, CONFIG)

    def test_phase6_database_validation_accepts_only_the_allowlisted_migrator(self):
        app = dict(
            APP,
            app_id="romanlms-phase6-backend",
            environment="phase6-staging",
            image_namespace="ghcr.io/romanysrael-cmd/romanlms-phase6-backend",
            migration_image_namespace="ghcr.io/romanysrael-cmd/romanlms-phase6-migrator",
            image_revision_mode="caller",
        )
        config = {"applications": {app["app_id"]: app}}
        value = request(
            operation="validate-database",
            app_id=app["app_id"],
            environment="phase6-staging",
            migration_image=f"{app['migration_image_namespace']}@sha256:{DIGEST}",
        )
        value.pop("image")
        value.pop("strategy")
        value["registry_token"] = GITHUB_APP_TOKEN_SAMPLE
        selected, accepted = deploy.validate_request(value, config)
        self.assertEqual(selected["app_id"], "romanlms-phase6-backend")
        self.assertEqual(accepted["migration_image"], f"{app['migration_image_namespace']}@sha256:{DIGEST}")

    def test_phase6_database_validation_rejects_an_unapproved_migrator_package(self):
        app = dict(
            APP,
            app_id="romanlms-phase6-backend",
            environment="phase6-staging",
            image_namespace="ghcr.io/romanysrael-cmd/romanlms-phase6-backend",
            migration_image_namespace="ghcr.io/romanysrael-cmd/romanlms-phase6-migrator",
        )
        config = {"applications": {app["app_id"]: app}}
        value = request(
            operation="validate-database",
            app_id=app["app_id"],
            environment="phase6-staging",
            migration_image=f"ghcr.io/attacker/migrator@sha256:{DIGEST}",
        )
        value.pop("image")
        value.pop("strategy")
        value["registry_token"] = GITHUB_APP_TOKEN_SAMPLE
        with self.assertRaisesRegex(deploy.DeploymentError, "allowlisted GHCR package"):
            deploy.validate_request(value, config)

    def test_unhealthy_test_requires_an_explicit_server_policy(self):
        value = request(operation="unhealthy-test")
        value.pop("strategy")
        with self.assertRaisesRegex(deploy.DeploymentError, "not enabled"):
            deploy.validate_request(value, CONFIG)


class UniversalServiceDeploymentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.examples = json.loads((ROOT / "examples" / "application-profiles.json").read_text(encoding="utf-8"))

    def app(self, app_id):
        return copy.deepcopy(self.examples["applications"][app_id] | {"allowed_platform_shas": [WORKFLOW_SHA]})

    def test_service_request_is_profile_and_digest_allowlisted(self):
        app = self.app("sample-worker")
        value = request(
            operation="deploy-service", app_id=app["app_id"], repository=app["repository"],
            environment=app["environment"], strategy=app["strategy"],
            image=app["image_namespace"] + "@sha256:" + DIGEST,
        )
        value["build_spec_sha256"] = deploy._canonical_json_sha256(app["build"])
        config = {"applications": {app["app_id"]: app}}
        validated, _ = deploy.validate_request(value, config)
        self.assertEqual(validated["deployment_profile"], "worker")
        with self.assertRaisesRegex(deploy.DeploymentError, "allowlisted GHCR package"):
            deploy.validate_request({**value, "image": "ghcr.io/attacker/worker@sha256:" + DIGEST}, config)

    def test_service_request_rejects_a_profile_without_service_adapter(self):
        with self.assertRaisesRegex(deploy.DeploymentError, "no approved service deployment adapter"):
            deploy.validate_request(request(operation="deploy-service"), CONFIG)

    def test_romandrive_container_is_non_root_quota_scoped_and_private(self):
        app = self.app("romandrive")
        value = request(commit_sha=SHA)
        image = app["image_namespace"] + "@sha256:" + DIGEST
        with mock.patch.object(deploy, "require_stateful_web_storage"), \
             mock.patch.object(deploy, "_romandrive_parent_block_device_path", return_value="/dev/sdd"), \
             mock.patch.object(Path, "mkdir"), mock.patch.object(Path, "chmod"), \
             mock.patch.object(deploy.os, "chown", create=True), \
             mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "42042 ------------P-- /srv/data/romandrive/work/temp\n", "")), \
             mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/romandrive.env")), \
             mock.patch.object(deploy, "_env_file_values", return_value={
                 "POSTGRES_HOST": "roman-platform-romandrive-postgres", "POSTGRES_DB": "romandrive",
                 "POSTGRES_USER": "romandrive_app", "POSTGRES_PASSWORD_FILE": "/run/secrets/romandrive_app_db_password",
                 "NEXTCLOUD_ADMIN_USER_FILE": "/run/secrets/romandrive_admin_user",
                 "NEXTCLOUD_ADMIN_PASSWORD_FILE": "/run/secrets/romandrive_admin_password",
                 "NEXTCLOUD_DATA_DIR": "/var/lib/romandrive/data",
                 "NEXTCLOUD_TRUSTED_DOMAINS": "roman-server.tailafb7a7.ts.net",
                 "ROMANDRIVE_TRUSTED_DOMAIN": "roman-server.tailafb7a7.ts.net",
                 "ROMANDRIVE_TRUSTED_PROXY": "172.30.76.1",
                 "ROMANDRIVE_OVERWRITE_PROTOCOL": "https",
             }), \
             mock.patch.object(deploy, "_stateful_web_database_env", return_value=(Path("/safe/romandrive.env"), Path("/safe/postgres.env"))), \
             mock.patch.object(deploy, "_secure_romandrive_secret_file", return_value=Path("/safe/password")):
            args = deploy._service_container_args(app, value, image, "roman-platform-romandrive-aaaaaaaaaaaa")
        self.assertIn("--read-only", args)
        self.assertIn("--cap-drop", args)
        self.assertIn("ALL", args)
        self.assertIn("--security-opt", args)
        self.assertIn("no-new-privileges:true", args)
        self.assertIn("--user", args)
        self.assertIn("33:33", args)
        self.assertIn("--group-add", args)
        self.assertIn("42042", args)
        self.assertIn("42045", args)
        self.assertIn("42043", args)
        self.assertIn("--memory", args)
        self.assertIn("256m", args)
        self.assertIn("--cpus", args)
        self.assertIn("0.25", args)
        self.assertIn("--device-read-bps", args)
        self.assertIn("/dev/sdd:20000000", args)
        self.assertIn("--device-write-bps", args)
        self.assertIn("/dev/sdd:10000000", args)
        self.assertIn("172.30.76.3", args)
        self.assertIn("roman.platform.component=app", args)
        self.assertEqual(args[:2], ["docker", "create"])
        self.assertNotIn("--detach", args)
        self.assertNotIn("--publish", args)
        self.assertIn("type=bind,src=/srv/data/romandrive,dst=/var/lib/romandrive", args)
        self.assertIn("type=bind,src=/srv/apps/romandrive/html,dst=/var/www/html", args)
        self.assertIn("type=bind,src=/srv/apps/romandrive/config,dst=/var/www/html/config", args)
        self.assertIn("type=bind,src=/run/roman-platform/romandrive-quota,dst=/run/romandrive-quota,readonly", args)
        self.assertIn("type=bind,src=/etc/roman-platform/romandrive/postgres-app-password,dst=/run/secrets/romandrive_app_db_password,readonly", args)
        self.assertIn("type=bind,src=/etc/roman-platform/romandrive/nextcloud-admin-user,dst=/run/secrets/romandrive_admin_user,readonly", args)
        self.assertIn("type=bind,src=/etc/roman-platform/romandrive/nextcloud-admin-password,dst=/run/secrets/romandrive_admin_password,readonly", args)
        self.assertFalse(any("docker.sock" in arg for arg in args))

    def test_romandrive_runtime_environment_requires_fixed_private_https_identity(self):
        app = self.app("romandrive")
        app_env = {
            "POSTGRES_HOST": "roman-platform-romandrive-postgres",
            "POSTGRES_DB": "romandrive",
            "POSTGRES_USER": "romandrive_app",
            "POSTGRES_PASSWORD_FILE": "/run/secrets/romandrive_app_db_password",
            "NEXTCLOUD_ADMIN_USER_FILE": "/run/secrets/romandrive_admin_user",
            "NEXTCLOUD_ADMIN_PASSWORD_FILE": "/run/secrets/romandrive_admin_password",
            "NEXTCLOUD_DATA_DIR": "/var/lib/romandrive/data",
            "NEXTCLOUD_TRUSTED_DOMAINS": "roman-server.tailafb7a7.ts.net",
            "ROMANDRIVE_TRUSTED_DOMAIN": "roman-server.tailafb7a7.ts.net",
            "ROMANDRIVE_TRUSTED_PROXY": "172.30.76.1",
            "ROMANDRIVE_OVERWRITE_PROTOCOL": "https",
        }
        db_env = {
            "POSTGRES_DB": "romandrive",
            "POSTGRES_USER": "romandrive_cluster_admin",
            "POSTGRES_PASSWORD_FILE": "/run/secrets/romandrive_postgres_admin_password",
        }

        def call_with(values):
            with mock.patch.object(deploy, "_service_runtime_env_file", return_value=Path("/safe/runtime.env")), \
                 mock.patch.object(deploy, "_env_file_values", side_effect=[values, db_env]), \
                 mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/postgres.env")), \
                 mock.patch.object(deploy, "_secure_romandrive_secret_file", return_value=Path("/safe/secret")):
                return deploy._stateful_web_database_env(app)

        self.assertEqual(call_with(app_env), (Path("/safe/runtime.env"), Path("/safe/postgres.env")))
        for key, value in (
            ("ROMANDRIVE_TRUSTED_DOMAIN", "https://evil.example"),
            ("ROMANDRIVE_TRUSTED_DOMAIN", "drive.example.invalid"),
            ("NEXTCLOUD_TRUSTED_DOMAINS", "other.example"),
            ("ROMANDRIVE_TRUSTED_PROXY", "0.0.0.0"),
            ("ROMANDRIVE_OVERWRITE_PROTOCOL", "http"),
            ("UNAPPROVED_SECRET", "must-not-enter-runtime"),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(deploy.DeploymentError, "application environment"):
                call_with({**app_env, key: value})

    def test_romandrive_route_targets_internal_app_ip_and_disables_request_buffering(self):
        route = deploy._route_content(self.app("romandrive"), 8080)
        self.assertIn("proxy_pass http://172.30.76.4:8080;", route)
        self.assertIn("proxy_request_buffering off;", route)
        self.assertIn("proxy_read_timeout 3600s;", route)
        self.assertIn("proxy_set_header X-Forwarded-For $http_x_forwarded_for;", route)
        self.assertNotIn("$proxy_add_x_forwarded_for", route)
        self.assertNotIn("127.0.0.1:18110", route)

    def test_romandrive_readiness_uses_the_allowlisted_private_host_and_https(self):
        app = self.app("romandrive")
        with mock.patch.object(deploy, "_stateful_web_database_env", return_value=(Path("/safe/runtime.env"), Path("/safe/db.env"))), \
             mock.patch.object(deploy, "_env_file_values", return_value={"ROMANDRIVE_TRUSTED_DOMAIN": "roman-server.tailafb7a7.ts.net"}):
            headers = deploy._stateful_web_readiness_headers(app)
        self.assertEqual(headers, {
            "Host": "roman-server.tailafb7a7.ts.net", "X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1",
        })

    def test_romandrive_active_container_identity_rejects_ports_and_extra_networks(self):
        app = self.app("romandrive")
        runtime = app["runtime"]
        commit = "a" * 40
        image = app["image_namespace"] + "@sha256:" + DIGEST
        name = deploy._service_container_name(app, commit)
        web_name = deploy._stateful_web_web_container_name(app, commit)
        release = {"commit_sha": commit, "image": image, "container": name, "web_container": web_name}
        mounts = [
            (runtime["storage_root"], runtime["storage_container_path"], True),
            (runtime["html_root"], runtime["html_container_path"], True),
            (runtime["config_root"], runtime["config_container_path"], True),
            ("/run/roman-platform/romandrive-quota", "/run/romandrive-quota", False),
            (runtime["app_db_password_file"], "/run/secrets/romandrive_app_db_password", False),
            (runtime["nextcloud_admin_user_file"], "/run/secrets/romandrive_admin_user", False),
            (runtime["nextcloud_admin_password_file"], "/run/secrets/romandrive_admin_password", False),
        ]
        details = {
            "Name": f"/{name}",
            "Config": {"Image": image, "User": "33:33", "Labels": {
                "roman.platform.app": "romandrive", "roman.platform.profile": "stateful-web",
                "roman.platform.component": "app", "io.roman.deployment.caller-revision": commit,
            }},
            "HostConfig": {"ReadonlyRootfs": True, "NetworkMode": runtime["network"],
                "RestartPolicy": {"Name": "unless-stopped"}, "Memory": 256 * 1024**2,
                "NanoCpus": 250_000_000, "PidsLimit": 40, "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"], "PortBindings": {},
                "GroupAdd": [str(runtime["storage_gid"]), str(runtime["quota_broker_gid"]), str(runtime["secret_gid"])]},
            "Mounts": [{"Source": source, "Destination": destination, "RW": rw} for source, destination, rw in mounts],
            "State": {"Status": "running"},
            "NetworkSettings": {"Networks": {
                runtime["network"]: {"IPAddress": runtime["app_ip"], "IPAMConfig": {"IPv4Address": runtime["app_ip"]}, "MacAddress": runtime["upload_guard_mac"]},
                runtime["database_network"]: {"IPAddress": runtime["app_database_ip"], "IPAMConfig": {"IPv4Address": runtime["app_database_ip"]}},
            }},
        }
        def inspect(value):
            return subprocess.CompletedProcess([], 0, json.dumps(value), "")
        web_details = {
            "Name": f"/{web_name}",
            "Config": {"Image": image, "User": "33:33", "Entrypoint": ["/usr/sbin/nginx"], "Cmd": ["-g", "daemon off;"],
                "Labels": {"roman.platform.app": "romandrive", "roman.platform.profile": "stateful-web",
                    "roman.platform.component": "nginx", "io.roman.deployment.caller-revision": commit},
                "Healthcheck": {"Test": ["CMD-SHELL", "php /usr/local/bin/romandrive-nginx-healthcheck.php"]}},
            "HostConfig": {"ReadonlyRootfs": True, "NetworkMode": runtime["network"],
                "RestartPolicy": {"Name": "unless-stopped"}, "Memory": 48 * 1024**2,
                "NanoCpus": 50_000_000, "PidsLimit": 12, "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"], "PortBindings": {},
                "GroupAdd": [str(runtime["storage_gid"])]},
            "Mounts": [
                {"Source": runtime["html_root"], "Destination": runtime["html_container_path"], "RW": False},
                {"Source": runtime["nginx_body_root"], "Destination": runtime["nginx_body_container_path"], "RW": True},
            ],
            "State": {"Status": "running"},
            "NetworkSettings": {"Networks": {runtime["network"]: {
                "IPAddress": runtime["web_ip"], "IPAMConfig": {"IPv4Address": runtime["web_ip"]},
            }}},
        }
        inspect_results = [inspect(details), inspect(web_details)]
        with mock.patch.object(deploy, "run_command", side_effect=inspect_results):
            self.assertTrue(deploy._service_container_available(app, release))
        prestart_details = copy.deepcopy(details)
        prestart_details["State"]["Status"] = "created"
        for network in prestart_details["NetworkSettings"]["Networks"].values():
            network["IPAddress"] = ""
        prestart_web_details = copy.deepcopy(web_details)
        prestart_web_details["State"]["Status"] = "created"
        prestart_web_details["NetworkSettings"]["Networks"][runtime["network"]]["IPAddress"] = ""
        with mock.patch.object(deploy, "run_command", side_effect=[inspect(prestart_details), inspect(prestart_web_details)]):
            self.assertTrue(deploy._service_container_available(app, release))
        unassigned_running = copy.deepcopy(prestart_details)
        unassigned_running["State"]["Status"] = "running"
        with mock.patch.object(deploy, "run_command", side_effect=[inspect(unassigned_running)]):
            self.assertFalse(deploy._service_container_available(app, release, require_web=False))
        wrong_reserved_ip = copy.deepcopy(prestart_details)
        wrong_reserved_ip["NetworkSettings"]["Networks"][runtime["network"]]["IPAMConfig"]["IPv4Address"] = "172.30.76.99"
        with mock.patch.object(deploy, "run_command", side_effect=[inspect(wrong_reserved_ip)]):
            self.assertFalse(deploy._service_container_available(app, release, require_web=False))
        missing_storage_group = copy.deepcopy(details)
        missing_storage_group["HostConfig"]["GroupAdd"].remove(str(runtime["storage_gid"]))
        with mock.patch.object(deploy, "run_command", side_effect=[inspect(missing_storage_group), inspect(web_details)]):
            self.assertFalse(deploy._service_container_available(app, release))
        extra_storage_group = copy.deepcopy(web_details)
        extra_storage_group["HostConfig"]["GroupAdd"].append("42044")
        with mock.patch.object(deploy, "run_command", side_effect=[inspect(details), inspect(extra_storage_group)]):
            self.assertFalse(deploy._service_container_available(app, release))
        exposed = copy.deepcopy(details)
        exposed["HostConfig"]["PortBindings"] = {"8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18110"}]}
        with mock.patch.object(deploy, "run_command", side_effect=[inspect(exposed), inspect(web_details)]):
            self.assertFalse(deploy._service_container_available(app, release))
        extra_network = copy.deepcopy(details)
        extra_network["NetworkSettings"]["Networks"]["bridge"] = {"IPAddress": "172.17.0.9"}
        with mock.patch.object(deploy, "run_command", side_effect=[inspect(extra_network), inspect(web_details)]):
            self.assertFalse(deploy._service_container_available(app, release))

    def test_romandrive_web_sidecar_is_readonly_bounded_and_gets_only_quota_backed_request_temp(self):
        app = self.app("romandrive")
        image = app["image_namespace"] + "@sha256:" + DIGEST
        with mock.patch.object(deploy, "_stateful_web_prepare_nginx_body", return_value=Path("/srv/data/romandrive/work/nginx-body")), \
             mock.patch.object(deploy, "_romandrive_parent_block_device_path", return_value="/dev/sdd"), \
             mock.patch.object(Path, "is_dir", return_value=True), \
             mock.patch.object(Path, "resolve", return_value=Path("/srv/apps/romandrive/html")):
            args = deploy._stateful_web_web_container_args(app, image, SHA)
        self.assertEqual(args[:2], ["docker", "create"])
        self.assertIn("--entrypoint", args)
        self.assertIn("/usr/sbin/nginx", args)
        self.assertIn("--read-only", args)
        self.assertIn("/var/lib/nginx/tmp:rw,nosuid,nodev,noexec,size=8m,uid=33,gid=33", args)
        self.assertIn("/var/lib/nginx/logs:rw,nosuid,nodev,noexec,size=8m,uid=33,gid=33", args)
        self.assertIn("--user", args)
        self.assertIn("33:33", args)
        self.assertIn("--memory", args)
        self.assertIn("48m", args)
        self.assertIn("--group-add", args)
        self.assertIn("42045", args)
        self.assertIn("--cpus", args)
        self.assertIn("0.05", args)
        self.assertIn("--pids-limit", args)
        self.assertIn("12", args)
        self.assertIn("172.30.76.4", args)
        self.assertIn("type=bind,src=/srv/apps/romandrive/html,dst=/var/www/html,readonly", args)
        self.assertIn("type=bind,src=/srv/data/romandrive/work/nginx-body,dst=/var/lib/romandrive/work/nginx-body", args)
        self.assertIn("php /usr/local/bin/romandrive-nginx-healthcheck.php", args)
        self.assertNotIn("--publish", args)
        self.assertFalse(any("docker.sock" in value or "postgres" in value or "config_root" in value for value in args))

    def test_romandrive_start_failure_requires_confirmed_container_state_before_recovery(self):
        name = "roman-platform-romandrive-aaaaaaaaaaaa"
        with mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "created\n", "")):
            self.assertFalse(deploy._stateful_web_candidate_may_have_started(name))
        with mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "running\n", "")):
            self.assertTrue(deploy._stateful_web_candidate_may_have_started(name))
        with mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 1, "", "Error: No such object")):
            self.assertFalse(deploy._stateful_web_candidate_may_have_started(name))
        with mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 1, "", "permission denied")):
            self.assertTrue(deploy._stateful_web_candidate_may_have_started(name))

    def test_upload_guard_preflight_requires_root_owned_source_and_enabled_active_timer(self):
        path = Path("C:/fixed/romandrive-network-guard.py")
        safe_file = SimpleNamespace(st_mode=stat.S_IFREG | 0o750, st_uid=0)
        command_calls = []
        def command(args, **kwargs):
            command_calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(deploy, "ROMANDRIVE_UPLOAD_GUARD_SCRIPT", path), \
             mock.patch.object(Path, "lstat", return_value=safe_file), \
             mock.patch.object(Path, "resolve", return_value=path), \
             mock.patch.object(deploy, "run_command", side_effect=command):
            deploy._stateful_web_require_upload_guard()
        self.assertEqual(
            command_calls,
            [
                ["systemctl", "is-enabled", "--quiet", deploy.ROMANDRIVE_UPLOAD_GUARD_TIMER],
                ["systemctl", "is-active", "--quiet", deploy.ROMANDRIVE_UPLOAD_GUARD_TIMER],
            ],
        )

        unsafe_file = SimpleNamespace(st_mode=stat.S_IFREG | 0o770, st_uid=0)
        with mock.patch.object(deploy, "ROMANDRIVE_UPLOAD_GUARD_SCRIPT", path), \
             mock.patch.object(Path, "lstat", return_value=unsafe_file), \
             mock.patch.object(Path, "resolve", return_value=path):
            with self.assertRaisesRegex(deploy.DeploymentError, "unsafe ownership"):
                deploy._stateful_web_require_upload_guard()

    def test_upload_guard_apply_starts_guard_and_verifies_the_live_qdisc(self):
        path = Path("C:/fixed/romandrive-network-guard.py")
        safe_file = SimpleNamespace(st_mode=stat.S_IFREG | 0o750, st_uid=0)
        calls = []
        timeouts = []
        def command(args, **kwargs):
            calls.append(args)
            timeouts.append(kwargs.get("timeout"))
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(deploy, "ROMANDRIVE_UPLOAD_GUARD_SCRIPT", path), \
             mock.patch.object(Path, "lstat", return_value=safe_file), \
             mock.patch.object(Path, "resolve", return_value=path), \
             mock.patch.object(deploy, "run_command", side_effect=command):
            deploy._stateful_web_apply_upload_guard()
        self.assertEqual(calls[2], ["systemctl", "start", deploy.ROMANDRIVE_UPLOAD_GUARD_SERVICE])
        self.assertEqual(timeouts[2], 120)
        self.assertEqual(calls[3], ["/usr/bin/python3", "-I", str(path), "--check"])
        calls.clear()

        def missing_guard(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 1 if args[-1] == "--check" else 0, "", "")

        with mock.patch.object(deploy, "ROMANDRIVE_UPLOAD_GUARD_SCRIPT", path), \
             mock.patch.object(Path, "lstat", return_value=safe_file), \
             mock.patch.object(Path, "resolve", return_value=path), \
             mock.patch.object(deploy, "run_command", side_effect=missing_guard):
            with self.assertRaisesRegex(deploy.DeploymentError, "no verified upload bandwidth limit"):
                deploy._stateful_web_apply_upload_guard()

    def test_romandrive_first_release_starts_fpm_before_web_sidecar_and_routes_only_to_web(self):
        app = self.app("romandrive")
        image = app["image_namespace"] + "@sha256:" + DIGEST
        value = request(
            operation="deploy-service", app_id="romandrive", image=image, commit_sha=SHA,
            platform_sha=WORKFLOW_SHA,
        )
        starts = []
        command_calls = []
        timeline = []

        def command(args, **_kwargs):
            command_calls.append(args)
            if args[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess(args, 1, "", "Error: No such object")
            if args[:2] == ["docker", "start"]:
                starts.append(args[2])
                timeline.append(f"start:{args[2]}")
            return subprocess.CompletedProcess(args, 0, "", "")

        with tempfile.TemporaryDirectory(prefix="romandrive-state-", dir="D:\\CodexTemp") as temp:
            app["state_file"] = str(Path(temp) / "state" / "romandrive.json")
            with deploy.contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(deploy, "run_command", side_effect=command))
                for target in (
                    "require_stateful_web_storage", "_stateful_web_backup_preflight", "_verify_image",
                    "_service_network", "_ensure_stateful_web_database", "_stateful_web_attach_database_network",
                    "_wait_service_container", "verify_release_origin", "_stateful_web_set_maintenance",
                    "_stateful_web_require_upload_guard",
                    "_wait_http", "_stateful_web_install_cron", "_stateful_web_readiness_headers",
                    "_append_audit", "_write_metrics",
                ):
                    stack.enter_context(mock.patch.object(deploy, target))
                stack.enter_context(mock.patch.object(
                    deploy, "_stateful_web_apply_upload_guard", side_effect=lambda: timeline.append("guard"),
                ))
                stack.enter_context(mock.patch.object(
                    deploy, "registry_session", return_value=deploy.contextlib.nullcontext({}),
                ))
                stack.enter_context(mock.patch.object(
                    deploy, "_service_container_args", return_value=["docker", "create", "fpm"],
                ))
                web_args = stack.enter_context(mock.patch.object(
                    deploy, "_stateful_web_web_container_args", return_value=["docker", "create", "web"],
                ))
                stack.enter_context(mock.patch.object(deploy, "_service_container_available", return_value=True))
                stack.enter_context(mock.patch.object(deploy, "_stateful_web_initialize_route", return_value="return 503;\\n"))
                stack.enter_context(mock.patch.object(deploy, "_stateful_web_route_to_maintenance", return_value="return 503;\\n"))
                stack.enter_context(mock.patch.object(
                    deploy, "_stateful_web_pause_cron",
                    return_value={"service": None, "timer": None, "active": False, "enabled": False},
                ))
                set_route = stack.enter_context(mock.patch.object(deploy, "_set_stateful_web_route"))
                result = deploy._deploy_service(value, app)

            web_name = deploy._stateful_web_web_container_name(app, SHA)
            self.assertEqual(starts, [deploy._service_container_name(app, SHA), web_name])
            self.assertLess(timeline.index(f"start:{deploy._service_container_name(app, SHA)}"), timeline.index("guard"))
            self.assertLess(timeline.index("guard"), timeline.index(f"start:{web_name}"))
            self.assertEqual(web_args.call_args.args, (app, image, SHA))
            self.assertIn("proxy_pass http://172.30.76.4:8080;", set_route.call_args.args[1])
            self.assertEqual(result["commit_sha"], SHA)
            release_state = json.loads(Path(app["state_file"]).read_text(encoding="utf-8"))
            self.assertEqual(release_state["active"]["web_container"], web_name)

    def test_romandrive_database_container_is_pinned_bounded_and_unpublished(self):
        app = self.app("romandrive")
        root_file = SimpleNamespace(st_mode=stat.S_IFREG | 0o444, st_uid=0)
        with mock.patch.object(deploy, "_stateful_web_database_env", return_value=(Path("/safe/runtime.env"), Path("/safe/postgres.env"))), \
             mock.patch.object(deploy, "_secure_romandrive_secret_file", return_value=Path("/safe/secret")), \
             mock.patch.object(deploy, "ROMANDRIVE_DB_INIT_SCRIPT", Path("/opt/roman-platform/controller/romandrive-db-init.sh")), \
             mock.patch.object(Path, "lstat", return_value=root_file), \
             mock.patch.object(Path, "mkdir"), mock.patch.object(Path, "chmod"), mock.patch.object(Path, "iterdir", return_value=iter([])), \
             mock.patch.object(deploy.os, "chown", create=True):
            args = deploy._stateful_web_database_container_args(app)
        self.assertIn("docker", args)
        self.assertIn("--read-only", args)
        self.assertIn("--cap-drop", args)
        self.assertIn("ALL", args)
        self.assertIn("--security-opt", args)
        self.assertIn("no-new-privileges:true", args)
        self.assertIn("--user", args)
        self.assertIn("70:70", args)
        self.assertIn("--network", args)
        self.assertIn("roman-platform-romandrive-database", args)
        self.assertIn("172.30.78.4", args)
        self.assertIn("--memory", args)
        self.assertIn("64m", args)
        self.assertIn("--cpus", args)
        self.assertIn("0.08", args)
        self.assertIn("--pids-limit", args)
        self.assertIn("24", args)
        self.assertIn("docker.io/library/postgres:18-alpine@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5", args)
        self.assertNotIn("--publish", args)
        self.assertIn("type=bind,src=/srv/databases/romandrive/postgresql,dst=/var/lib/postgresql", args)
        self.assertIn("type=bind,src=/etc/roman-platform/romandrive/postgres-admin-password,dst=/run/secrets/romandrive_postgres_admin_password,readonly", args)
        self.assertIn("type=bind,src=/etc/roman-platform/romandrive/postgres-app-password,dst=/run/secrets/romandrive_app_db_password,readonly", args)
        self.assertIn("type=bind,src=/etc/roman-platform/romandrive/postgres-backup-password,dst=/run/secrets/romandrive_backup_db_password,readonly", args)
        self.assertEqual(args[-9:], [
            app["database"]["image"], "-c", "shared_buffers=32MB", "-c", "max_connections=20",
            "-c", "work_mem=2MB", "-c", "maintenance_work_mem=16MB",
        ])

    def test_romandrive_database_container_refuses_nonempty_unidentified_storage(self):
        app = self.app("romandrive")
        root_file = SimpleNamespace(st_mode=stat.S_IFREG | 0o444, st_uid=0)
        with mock.patch.object(deploy, "_stateful_web_database_env", return_value=(Path("/safe/runtime.env"), Path("/safe/postgres.env"))), \
             mock.patch.object(deploy, "_secure_romandrive_secret_file", return_value=Path("/safe/secret")), \
             mock.patch.object(Path, "lstat", return_value=root_file), \
             mock.patch.object(Path, "mkdir"), mock.patch.object(Path, "chmod"), mock.patch.object(Path, "iterdir", return_value=iter([Path("/srv/databases/romandrive/postgresql/unknown")])), \
             mock.patch.object(deploy.os, "chown", create=True):
            with self.assertRaisesRegex(deploy.DeploymentError, "does not identify a PostgreSQL 18 data directory"):
                deploy._stateful_web_database_container_args(app)

    def test_romandrive_route_allows_large_streamed_private_transfers(self):
        route = deploy._route_content(self.app("romandrive"), 8080)
        self.assertIn("client_max_body_size 12g;", route)
        self.assertIn("client_body_timeout 3600s;", route)
        self.assertIn("proxy_request_buffering off;", route)
        self.assertIn("proxy_read_timeout 3600s;", route)
        self.assertIn("proxy_set_header X-Forwarded-Proto https;", route)
        self.assertNotIn("client_max_body_size 12g;", deploy._route_content(self.app("sample-worker"), 18100))

    def test_romandrive_site_is_loopback_only_and_includes_the_managed_route(self):
        app = self.app("romandrive")
        site = deploy._stateful_web_site_content(app)
        self.assertIn("listen 127.0.0.1:18110;", site)
        self.assertIn(f"include {deploy.ROMANDRIVE_ROUTE_FILE};", site)
        self.assertIn("client_max_body_size 12g;", site)
        self.assertIn("limit_req zone=romandrive_request_rate burst=60 nodelay;", site)
        self.assertIn("limit_conn romandrive_upload_connections 1;", site)
        self.assertIn("limit_conn romandrive_total_connections 4;", site)
        self.assertIn("limit_rate 4m;", site)
        self.assertNotIn("listen 0.0.0.0", site)

    def test_romandrive_first_route_install_is_root_scoped_and_starts_at_503(self):
        with tempfile.TemporaryDirectory(prefix="romandrive-nginx-", dir="D:\\CodexTemp") as tmp:
            root = Path(tmp)
            route_dir = root / "roman-platform"
            site_dir = root / "conf.d"
            route_dir.mkdir()
            site_dir.mkdir()
            route_path = route_dir / "active-romandrive.conf"
            site_path = site_dir / "roman-platform-app-romandrive.conf"
            app = self.app("romandrive")
            app["route_file"] = str(route_path)
            app["nginx_site"]["site_file"] = str(site_path)
            root_directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
            root_file = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0)
            original_lstat = Path.lstat

            def lstat(path):
                if path in {route_dir, site_dir}:
                    return root_directory
                if path in {route_path, site_path} and path.exists():
                    return root_file
                return original_lstat(path)

            with mock.patch.object(deploy, "ROMANDRIVE_ROUTE_FILE", route_path), \
                 mock.patch.object(deploy, "ROMANDRIVE_NGINX_SITE_FILE", site_path), \
                 mock.patch.object(Path, "lstat", new=lstat), \
                 mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                self.assertEqual(deploy._stateful_web_initialize_route(app), "return 503;\n")
                self.assertEqual(deploy._stateful_web_initialize_route(app), "return 503;\n")
            self.assertEqual(route_path.read_text(encoding="utf-8"), "return 503;\n")
            self.assertIn(str(route_path), site_path.read_text(encoding="utf-8"))
            self.assertEqual(run.call_count, 4)

    def test_romandrive_registry_explicitly_authorizes_manual_workflow_dispatch(self):
        app = copy.deepcopy(CONFIG["applications"]["romandrive"])
        self.assertEqual(app["workflow_event"], "workflow_dispatch")
        self.assertEqual(app["runtime_tmp_dir"], "/run/roman-platform")

    def test_stateful_web_preflight_allows_first_internal_network_creation_and_keeps_memory_floor(self):
        app = self.app("romandrive")
        missing_network = subprocess.CompletedProcess([], 1, "", "Error response from daemon: network roman-platform-romandrive not found")
        def resolve_test_path(value):
            if value == "/srv/apps":
                return "C:\\srv\\apps"
            if value == "/srv/apps/docker":
                return "C:\\srv\\apps\\docker"
            return value
        with mock.patch.object(deploy, "require_storage_mounts"), \
             mock.patch.object(deploy, "docker_root", return_value="/srv/apps/docker"), \
             mock.patch.object(deploy.os.path, "realpath", side_effect=resolve_test_path), \
             mock.patch.object(deploy.os.path, "isdir", return_value=True), \
             mock.patch.object(deploy.shutil, "disk_usage", return_value=SimpleNamespace(free=32 * 1024**3)), \
             mock.patch.object(deploy.os, "cpu_count", return_value=12), \
             mock.patch.object(deploy, "available_memory_bytes", return_value=4 * 1024**3), \
             mock.patch.object(deploy, "run_command", return_value=missing_network) as run:
            deploy.preflight(app)
            self.assertIn("docker", run.call_args.args[0])

        with mock.patch.object(deploy, "require_storage_mounts"), \
             mock.patch.object(deploy, "docker_root", return_value="/srv/apps/docker"), \
             mock.patch.object(deploy.os.path, "realpath", side_effect=resolve_test_path), \
             mock.patch.object(deploy.os.path, "isdir", return_value=True), \
             mock.patch.object(deploy.shutil, "disk_usage", return_value=SimpleNamespace(free=32 * 1024**3)), \
             mock.patch.object(deploy.os, "cpu_count", return_value=12), \
             mock.patch.object(deploy, "available_memory_bytes", return_value=3500 * 1024**2), \
             mock.patch.object(deploy, "run_command", return_value=missing_network):
            with self.assertRaisesRegex(deploy.DeploymentError, "available memory"):
                deploy.preflight(app)

    def test_docker_network_missing_detection_is_name_scoped_and_fail_closed(self):
        expected = "roman-platform-romandrive"
        self.assertTrue(deploy._docker_network_not_found(f"Error: No such network: {expected}", expected))
        self.assertTrue(deploy._docker_network_not_found(f"Error response from daemon: network {expected} not found", expected))
        self.assertFalse(deploy._docker_network_not_found("Error response from daemon: network another-app not found", expected))
        self.assertFalse(deploy._docker_network_not_found("permission denied while connecting to Docker", expected))

    def test_romandrive_cron_unit_uses_a_separate_bounded_container(self):
        app = {
            "app_id": "romandrive",
            "deployment_profile": "stateful-web",
            "image_namespace": "ghcr.io/romanysrael-cmd/roman-drive",
            "secret_refs": ["/etc/roman-platform/romandrive/runtime.env"],
            "runtime": {
                "network": "roman-platform-romandrive",
                "database_network": "roman-platform-romandrive-database",
                "filesystem_uuid": "4b49e434-9887-4cf0-a04c-4e97ed76f998",
                "backing_filesystem_uuid": "dd635258-6475-4588-b5c5-5de99eeed185",
                "storage_image_path": "/srv/data/romandrive-storage.img",
                "storage_image_bytes": 510000000000,
                "storage_device_path": "/dev/disk/by-uuid/dd635258-6475-4588-b5c5-5de99eeed185",
                "cron_storage_read_bps": 10000000,
                "cron_storage_write_bps": 5000000,
                "uid": 33,
                "gid": 33,
                "storage_gid": 42045,
                "secret_gid": 42043,
                "cron_resources": {"memory_mb": 64, "cpu_cores": 0.05, "pids_limit": 16},
            },
        }
        image = "ghcr.io/romanysrael-cmd/roman-drive@sha256:" + "a" * 64
        with mock.patch.object(deploy, "require_stateful_web_storage"), \
             mock.patch.object(deploy, "_romandrive_parent_block_device_path", return_value="/dev/sdd"), \
             mock.patch.object(deploy, "_service_runtime_env_file", return_value=Path("/etc/roman-platform/romandrive/runtime.env")), \
             mock.patch.object(deploy, "_stateful_web_database_env", return_value=(Path("/x"), Path("/y"))):
            service, timer = deploy._stateful_web_cron_unit_content(app, image)
        self.assertIn("docker run --rm --name roman-platform-romandrive-cron", service)
        self.assertIn("--memory 64m --cpus 0.05", service)
        self.assertIn("--pids-limit 16", service)
        self.assertIn("--device-read-bps /dev/sdd:10000000", service)
        self.assertIn("--device-write-bps /dev/sdd:5000000", service)
        self.assertIn("--network roman-platform-romandrive-database --user 33:33", service)
        self.assertIn("--group-add 42045", service)
        self.assertIn("--entrypoint php", service)
        self.assertIn("dst=/var/www/html,readonly", service)
        self.assertNotIn("postgres-app-password", service)
        self.assertIn("/var/www/html/cron.php", service)
        self.assertIn("ExecStopPost=-/usr/bin/docker rm --force roman-platform-romandrive-cron", service)
        self.assertIn("NoNewPrivileges=yes", service)
        self.assertIn("RestrictAddressFamilies=AF_UNIX", service)
        self.assertIn("OnUnitActiveSec=5min", timer)
        self.assertNotIn("docker.sock", service)
        self.assertNotIn("--publish", service)
        with mock.patch.object(deploy, "_service_runtime_env_file", return_value=Path("/etc/roman-platform/romandrive/runtime.env")), \
             mock.patch.object(deploy, "_stateful_web_database_env", return_value=(Path("/x"), Path("/y"))):
            with self.assertRaisesRegex(deploy.DeploymentError, "immutable image digest"):
                deploy._stateful_web_cron_unit_content(app, "ghcr.io/attacker/image:latest")
            with self.assertRaisesRegex(deploy.DeploymentError, "cron profile is invalid"):
                deploy._stateful_web_cron_unit_content({**app, "app_id": "other"}, image)

    def test_romandrive_backup_preflight_requires_root_owned_adapter_and_off_host_encryption(self):
        adapter = Path("/usr/local/libexec/roman-platform/romandrive-backup")
        info = SimpleNamespace(st_mode=stat.S_IFREG | 0o755, st_uid=0)
        ready = {"ok": True, "off_host": True, "encrypted": True, "repository_available": True}
        with mock.patch.object(deploy, "ROMANDRIVE_BACKUP_ADAPTER", adapter), \
             mock.patch.object(Path, "lstat", return_value=info), \
             mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, json.dumps(ready), "")) as run:
            deploy._stateful_web_backup_preflight()
        run.assert_called_once_with([str(adapter), "preflight"], timeout=30, check=False)

        for changed in (
            {**ready, "off_host": False},
            {**ready, "encrypted": False},
            {**ready, "repository_available": False},
            {key: value for key, value in ready.items() if key != "ok"},
        ):
            with self.subTest(status=changed), \
                 mock.patch.object(deploy, "ROMANDRIVE_BACKUP_ADAPTER", adapter), \
                 mock.patch.object(Path, "lstat", return_value=info), \
                 mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, json.dumps(changed), "")):
                with self.assertRaisesRegex(deploy.DeploymentError, "destination is not ready"):
                    deploy._stateful_web_backup_preflight()

    def test_only_explicit_private_pilot_policy_skips_the_offsite_backup_gate(self):
        with mock.patch.object(deploy, "_stateful_web_backup_preflight") as preflight:
            deploy._stateful_web_backup_gate({"runtime": {"private_pilot_without_offsite_backup": True}})
            preflight.assert_not_called()
            deploy._stateful_web_backup_gate({"runtime": {"private_pilot_without_offsite_backup": False}})
            preflight.assert_called_once_with()
            deploy._stateful_web_backup_gate({"runtime": {}})
            self.assertEqual(preflight.call_count, 2)

    def test_private_pilot_unbacked_rollout_requires_bounded_verified_storage(self):
        app = self.app("romandrive")
        with tempfile.TemporaryDirectory(prefix="romandrive-bounded-pilot-") as temp:
            config_root = Path(temp)
            (config_root / "config.php").write_text("<?php $CONFIG = ['installed' => true];\n", encoding="utf-8")
            app["runtime"]["config_root"] = str(config_root)
            state = {"active": {"app_id": "romandrive", "profile": "stateful-web", "commit_sha": SHA}}
            status = {
                "mount_verified": True,
                "project_quota_active": True,
                "kernel_limit_matches_effective": True,
                "writes_blocked": False,
                "project_usage_bytes": deploy.ROMANDRIVE_PRIVATE_PILOT_UNBACKED_ROLLOUT_MAX_BYTES,
                "active_upload_reservation_count": 0,
                "active_upload_reservations_bytes": 0,
            }
            with mock.patch.object(deploy, "_romandrive_broker_status", return_value=status):
                self.assertTrue(deploy._stateful_web_bounded_private_pilot_rollout_allowed(app, state))
                failed_pilot_state = {
                    **state,
                    "previous": {"app_id": "romandrive", "profile": "stateful-web", "commit_sha": "b" * 40},
                    "recovery_required": True,
                }
                self.assertTrue(deploy._stateful_web_bounded_private_pilot_rollout_allowed(app, failed_pilot_state))
                status["project_usage_bytes"] += 1
                self.assertFalse(deploy._stateful_web_bounded_private_pilot_rollout_allowed(app, state))
                self.assertFalse(deploy._stateful_web_bounded_private_pilot_rollout_allowed(app, failed_pilot_state))
                status["project_usage_bytes"] -= 1
                status["active_upload_reservation_count"] = 1
                self.assertFalse(deploy._stateful_web_bounded_private_pilot_rollout_allowed(app, state))
                status["active_upload_reservation_count"] = 0
                status["mount_verified"] = False
                self.assertFalse(deploy._stateful_web_bounded_private_pilot_rollout_allowed(app, state))
            app["runtime"]["private_pilot_without_offsite_backup"] = False
            self.assertFalse(deploy._stateful_web_bounded_private_pilot_rollout_allowed(app, state))

    def test_empty_initial_install_recovery_skips_snapshot_only_for_an_uninstalled_private_pilot(self):
        app = self.app("romandrive")
        state = {
            "active": {"app_id": "romandrive", "profile": "stateful-web"},
            "previous": None,
            "recovery_required": True,
        }
        with tempfile.TemporaryDirectory(prefix="romandrive-empty-recovery-") as temp:
            root = Path(temp)
            data = root / "storage" / "data"
            work = root / "storage" / "work"
            config_root = root / "config"
            data.mkdir(parents=True)
            work.mkdir(parents=True)
            config_root.mkdir()
            (config_root / "config.php").write_text("<?php $CONFIG = ['dbtype' => 'pgsql'];\n", encoding="utf-8")
            app["runtime"]["storage_root"] = str(root / "storage")
            app["runtime"]["config_root"] = str(config_root)

            self.assertTrue(deploy._stateful_web_empty_initial_install_recovery(app, state))

            php_slots = work / "php-tmp" / "sfi_file_sequence_test" / "slot_1.slots"
            php_slots.parent.mkdir(parents=True)
            php_slots.write_bytes(b"temporary PHP sequence metadata")
            self.assertTrue(deploy._stateful_web_empty_initial_install_recovery(app, state))
            (work / ".nextcloud-install-recovery").write_bytes(b"")
            self.assertTrue(deploy._stateful_web_empty_initial_install_recovery(app, state))
            (work / "upload.tmp").write_bytes(b"unclassified temporary data")
            self.assertFalse(deploy._stateful_web_empty_initial_install_recovery(app, state))
            (work / "upload.tmp").unlink()

            (data / "personal-file.bin").write_bytes(b"test")
            self.assertFalse(deploy._stateful_web_empty_initial_install_recovery(app, state))
            (data / "personal-file.bin").unlink()

            (config_root / "config.php").write_text(
                "<?php $CONFIG = ['installed' => true];\n", encoding="utf-8",
            )
            self.assertFalse(deploy._stateful_web_empty_initial_install_recovery(app, state))
            (config_root / "config.php").write_text("<?php $CONFIG = [];\n", encoding="utf-8")

            self.assertFalse(deploy._stateful_web_empty_initial_install_recovery(
                app, {**state, "previous": {"app_id": "romandrive"}},
            ))
            app["runtime"]["private_pilot_without_offsite_backup"] = False
            self.assertFalse(deploy._stateful_web_empty_initial_install_recovery(app, state))

    def test_installed_empty_private_pilot_recovery_requires_same_release_and_stock_install_files(self):
        app = self.app("romandrive")
        state = {
            "active": {"app_id": "romandrive", "profile": "stateful-web", "commit_sha": SHA},
            "previous": None,
            "recovery_required": True,
        }
        with tempfile.TemporaryDirectory(prefix="romandrive-installed-pilot-recovery-") as temp:
            root = Path(temp)
            data = root / "storage" / "data"
            work = root / "storage" / "work"
            config_root = root / "config"
            data.mkdir(parents=True)
            work.mkdir(parents=True)
            config_root.mkdir()
            (data / ".htaccess").write_bytes(b"# nextcloud\n")
            (data / "index.html").write_bytes(b"")
            (data / ".ncdata").write_bytes(b"Nextcloud data directory\n")
            (data / "nextcloud.log").write_bytes(b"initial install log\n")
            (config_root / "config.php").write_text(
                "<?php $CONFIG = ['installed' => true];\n", encoding="utf-8",
            )
            app["runtime"]["storage_root"] = str(root / "storage")
            app["runtime"]["config_root"] = str(config_root)

            self.assertTrue(deploy._stateful_web_installed_empty_private_pilot_recovery(app, state, SHA))
            empty_user_root = data / "admin"
            empty_user_root.mkdir()
            self.assertTrue(deploy._stateful_web_installed_empty_private_pilot_recovery(app, state, SHA))
            (empty_user_root / "personal-photo.jpg").write_bytes(b"personal data")
            self.assertFalse(deploy._stateful_web_installed_empty_private_pilot_recovery(app, state, SHA))
            (empty_user_root / "personal-photo.jpg").unlink()
            empty_user_root.rmdir()
            (data / "personal-photo.jpg").write_bytes(b"personal data")
            self.assertFalse(deploy._stateful_web_installed_empty_private_pilot_recovery(app, state, SHA))
            (data / "personal-photo.jpg").unlink()
            self.assertFalse(deploy._stateful_web_installed_empty_private_pilot_recovery(app, state, "c" * 40))
            (config_root / "config.php").write_text("<?php $CONFIG = [];\n", encoding="utf-8")
            self.assertFalse(deploy._stateful_web_installed_empty_private_pilot_recovery(app, state, SHA))
            self.assertFalse(deploy._stateful_web_installed_empty_private_pilot_recovery(
                app, {**state, "previous": {"app_id": "romandrive"}}, SHA,
            ))
            app["runtime"]["private_pilot_without_offsite_backup"] = False
            self.assertFalse(deploy._stateful_web_installed_empty_private_pilot_recovery(app, state, SHA))

    def test_romandrive_broker_status_allows_safe_read_only_state_and_rejects_invalid_limits(self):
        app = self.app("romandrive")
        runtime = app["runtime"]
        status = {
            "mount_verified": True,
            "filesystem_uuid": runtime["filesystem_uuid"],
            "filesystem_type": "ext4",
            "project_id": runtime["project_id"],
            "project_quota_active": True,
            "kernel_limit_matches_effective": True,
            "protected_headroom_bytes": 100_000_000_000,
            "writes_blocked": True,
            "filesystem_capacity_bytes": 983_000_000_000,
            "filesystem_available_bytes": 120_000_000_000,
            "project_usage_bytes": 320_000_000_000,
            "configured_quota_bytes": 300_000_000_000,
            "effective_quota_bytes": 300_000_000_000,
            "remaining_write_budget_bytes": 0,
        }
        self.assertTrue(deploy._valid_romandrive_broker_status({"ok": True, "status": status}, runtime))

        unknown_reservations = {**status, "effective_quota_bytes": None, "remaining_write_budget_bytes": None}
        self.assertTrue(deploy._valid_romandrive_broker_status({"ok": True, "status": unknown_reservations}, runtime))

        for invalid in (
            {**status, "effective_quota_bytes": 301_000_000_000},
            {**status, "writes_blocked": False},
            {**status, "filesystem_available_bytes": 984_000_000_000},
            {**status, "project_id": runtime["project_id"] + 1},
        ):
            with self.subTest(status=invalid):
                self.assertFalse(deploy._valid_romandrive_broker_status({"ok": True, "status": invalid}, runtime))

    def test_romandrive_backup_snapshot_requires_verified_snapshot_identity(self):
        adapter = Path("/usr/local/libexec/roman-platform/romandrive-backup")
        valid = {"ok": True, "verified": True, "snapshot_id": "abcdef0123456789", "snapshot_sha256": "a" * 64}
        with mock.patch.object(deploy, "ROMANDRIVE_BACKUP_ADAPTER", adapter), \
             mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, json.dumps(valid), "")) as run:
            self.assertEqual(deploy._stateful_web_backup_snapshot(SHA), {
                "snapshot_id": valid["snapshot_id"], "snapshot_sha256": valid["snapshot_sha256"],
            })
        run.assert_called_once_with([str(adapter), "snapshot", "--commit-sha", SHA], timeout=3600, check=False)

        for changed in (
            {**valid, "verified": False},
            {**valid, "snapshot_id": "bad id"},
            {**valid, "snapshot_sha256": "not-a-digest"},
        ):
            with self.subTest(status=changed), \
                 mock.patch.object(deploy, "ROMANDRIVE_BACKUP_ADAPTER", adapter), \
                 mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, json.dumps(changed), "")):
                with self.assertRaisesRegex(deploy.DeploymentError, "snapshot could not be verified"):
                    deploy._stateful_web_backup_snapshot(SHA)

        with mock.patch.object(deploy, "ROMANDRIVE_BACKUP_ADAPTER", adapter), \
             mock.patch.object(deploy, "run_command") as run:
            with self.assertRaisesRegex(deploy.DeploymentError, "release identity is invalid"):
                deploy._stateful_web_backup_snapshot("invalid")
        run.assert_not_called()

    def test_romandrive_schema_rollback_stays_fail_closed_without_compatibility_proof(self):
        app = self.app("romandrive")
        app["state_file"] = "/tmp/romandrive-state.json"
        state = {
            "active": {"profile": "stateful-web", "commit_sha": SHA},
            "previous": {"profile": "stateful-web", "commit_sha": "b" * 40},
        }
        with mock.patch.object(deploy, "_read_state", return_value=state):
            with self.assertRaisesRegex(deploy.DeploymentError, "schema-compatibility recovery adapter is verified"):
                deploy._rollback_service({"release": {}}, app)

    def test_romandrive_storage_preflight_requires_exact_uuid_project_and_active_quota(self):
        app = self.app("romandrive")
        quota_status = {
            "mount_verified": True,
            "filesystem_uuid": app["runtime"]["filesystem_uuid"],
            "filesystem_type": "ext4",
            "project_id": app["runtime"]["project_id"],
            "project_quota_active": True,
            "kernel_limit_matches_effective": True,
            "protected_headroom_bytes": 100_000_000_000,
            "writes_blocked": False,
            "filesystem_capacity_bytes": 983_000_000_000,
            "filesystem_available_bytes": 971_000_000_000,
            "project_usage_bytes": 0,
            "configured_quota_bytes": 300_000_000_000,
            "effective_quota_bytes": 300_000_000_000,
            "remaining_write_budget_bytes": 250_000_000_000,
        }
        with tempfile.TemporaryDirectory(prefix="romandrive-project-", dir="D:\\CodexTemp") as tmp:
            mount = Path(tmp) / "data-mount"
            root = mount
            (root / "data").mkdir(parents=True)
            (root / "lost+found").mkdir()
            (root / "work").mkdir()
            app["runtime"]["storage_root"] = str(root)
            findmnt = subprocess.CompletedProcess([], 0, json.dumps({"filesystems": [{
                "target": str(mount),
                "source": "/dev/sdd1",
                "uuid": app["runtime"]["filesystem_uuid"],
                "fstype": "ext4",
                "options": "rw,relatime,prjquota",
            }]}), "")
            lsattr = subprocess.CompletedProcess([], 0, f"42042 ------------P-- {root}\n", "")
            def command(args, **_kwargs):
                return findmnt if args[0] == "findmnt" else lsattr
            with mock.patch.object(deploy, "ROMANDRIVE_PROJECT_ROOT", root), \
                 mock.patch.object(deploy, "ROMANDRIVE_DATA_MOUNT", mount), \
                 mock.patch.object(deploy, "require_storage_mounts"), \
                 mock.patch.object(deploy, "_romandrive_storage_directory_ready", return_value=True), \
                 mock.patch.object(deploy, "_romandrive_mounted_storage_device", return_value=app["runtime"]["storage_device_path"]), \
                 mock.patch.object(deploy, "run_command", side_effect=command) as run, \
                 mock.patch.object(deploy, "_romandrive_broker_status", return_value=quota_status):
                self.assertEqual(deploy.require_stateful_web_storage(app), quota_status)
            self.assertEqual(run.call_count, 5)

            wrong_fs = subprocess.CompletedProcess([], 0, json.dumps({"filesystems": [{
                "target": str(mount), "uuid": "00000000-0000-0000-0000-000000000000",
                "fstype": "ext4", "options": "rw,prjquota",
            }]}), "")
            with mock.patch.object(deploy, "ROMANDRIVE_PROJECT_ROOT", root), \
                 mock.patch.object(deploy, "ROMANDRIVE_DATA_MOUNT", mount), \
                 mock.patch.object(deploy, "require_storage_mounts"), \
                 mock.patch.object(deploy, "_romandrive_storage_directory_ready", return_value=True), \
                 mock.patch.object(deploy, "run_command", return_value=wrong_fs), \
                 mock.patch.object(deploy, "_romandrive_broker_status") as broker:
                with self.assertRaisesRegex(deploy.DeploymentError, "registered ext4 project-quota filesystem"):
                    deploy.require_stateful_web_storage(app)
            broker.assert_not_called()

    def test_romandrive_io_limits_use_the_registered_outer_hdd_after_image_verification(self):
        runtime = self.app("romandrive")["runtime"]
        expected_path = "/dev/disk/by-uuid/dd635258-6475-4588-b5c5-5de99eeed185"
        image_device_number = 712
        outer_device_number = 801
        majors = {image_device_number: 7, outer_device_number: 8}
        minors = {image_device_number: 12, outer_device_number: 1}
        device_status = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=outer_device_number)
        mount_status = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=image_device_number)
        outer_status = SimpleNamespace(st_dev=outer_device_number)
        image_status = SimpleNamespace(
            st_mode=stat.S_IFREG | 0o600, st_uid=0,
            st_size=510_000_000_000, st_blocks=1_000_000_000,
        )
        with mock.patch.object(Path, "resolve", side_effect=[Path("/dev/sdd1"), Path("/dev/loop12")]), \
             mock.patch.object(Path, "stat", side_effect=[device_status, mount_status, outer_status]), \
             mock.patch.object(Path, "lstat", return_value=image_status), \
             mock.patch.object(Path, "read_text", return_value="/srv/data/romandrive-storage.img"), \
             mock.patch.object(deploy.os, "major", side_effect=majors.__getitem__, create=True), \
             mock.patch.object(deploy.os, "minor", side_effect=minors.__getitem__, create=True):
            self.assertEqual(deploy._romandrive_mounted_storage_device(runtime, "/dev/loop12"), expected_path)
        with mock.patch.object(Path, "resolve", side_effect=[Path("/dev/sdd1"), Path("/dev/loop12")]), \
             mock.patch.object(Path, "stat", side_effect=[device_status, mount_status, outer_status]), \
             mock.patch.object(Path, "lstat", return_value=image_status), \
             mock.patch.object(Path, "read_text", return_value="/srv/data/other.img"), \
             mock.patch.object(deploy.os, "major", side_effect=majors.__getitem__, create=True), \
             mock.patch.object(deploy.os, "minor", side_effect=minors.__getitem__, create=True):
            with self.assertRaisesRegex(deploy.DeploymentError, "fixed fully allocated file"):
                deploy._romandrive_mounted_storage_device(runtime, "/dev/loop12")
        with mock.patch.object(Path, "resolve", side_effect=[Path("/dev/sdd1"), Path("/dev/loop12")]), \
             mock.patch.object(Path, "stat", side_effect=[device_status, mount_status, outer_status]), \
             mock.patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFREG, st_uid=0,
                 st_size=510_000_000_000, st_blocks=1_000_000_000)), \
             mock.patch.object(Path, "read_text", return_value="/srv/data/romandrive-storage.img"), \
             mock.patch.object(deploy.os, "major", side_effect=majors.__getitem__, create=True), \
             mock.patch.object(deploy.os, "minor", side_effect=minors.__getitem__, create=True):
            with self.assertRaisesRegex(deploy.DeploymentError, "fixed fully allocated file"):
                deploy._romandrive_mounted_storage_device(runtime, "/dev/loop12")
        with mock.patch.object(deploy, "_romandrive_parent_block_device_path", return_value="/dev/sdd"):
            self.assertEqual(
                deploy._romandrive_storage_io_args(runtime),
                ["--device-read-bps", "/dev/sdd:20000000", "--device-write-bps", "/dev/sdd:10000000"],
            )
            self.assertEqual(
                deploy._romandrive_storage_io_args(runtime, cron=True),
                ["--device-read-bps", "/dev/sdd:10000000", "--device-write-bps", "/dev/sdd:5000000"],
            )
        unsafe = {**runtime, "storage_device_path": "/dev/sdd1"}
        with self.assertRaisesRegex(deploy.DeploymentError, "fixed UUID path"):
            deploy._romandrive_storage_io_args(unsafe)

    def test_romandrive_parent_io_device_is_derived_from_verified_sysfs_identity(self):
        device = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=849)
        disk = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=848)
        resolved_paths = iter((Path("/dev/sdd1"), Path("/sys/devices/pci0000:00/block/sdd/sdd1")))
        partition_markers = iter((True, False))
        major_numbers = {849: 8, 848: 8}
        minor_numbers = {849: 49, 848: 48}
        with mock.patch.object(Path, "resolve", side_effect=lambda *args, **kwargs: next(resolved_paths)), \
             mock.patch.object(Path, "stat", side_effect=(device, disk)), \
             mock.patch.object(Path, "is_file", side_effect=lambda: next(partition_markers)), \
             mock.patch.object(Path, "exists", return_value=False), \
             mock.patch.object(Path, "read_text", return_value="8:48"), \
             mock.patch.object(deploy.os, "major", side_effect=major_numbers.__getitem__, create=True), \
             mock.patch.object(deploy.os, "minor", side_effect=minor_numbers.__getitem__, create=True):
            self.assertEqual(
                deploy._romandrive_parent_block_device_path("/dev/disk/by-uuid/dd635258-6475-4588-b5c5-5de99eeed185"),
                "/dev/sdd",
            )

    def test_romandrive_network_must_match_the_registered_private_subnet(self):
        app = self.app("romandrive")
        runtime = app["runtime"]
        specs = {
            runtime["network"]: (runtime["network_subnet"], "172.30.76.1", True,
                                 {"com.docker.network.bridge.name": runtime["upload_guard_bridge"]}),
            runtime["database_network"]: (runtime["database_network_subnet"], "172.30.78.1", True, {}),
        }
        def inspect(args, **_kwargs):
            name = args[-1]
            subnet, gateway, internal, options = specs[name]
            payload = {"Driver": "bridge", "Scope": "local", "Internal": internal,
                       "Labels": {"roman.platform.app": "romandrive", "roman.platform.managed-by": "roman-infrastructure"},
                       "IPAM": {"Config": [{"Subnet": subnet, "Gateway": gateway}]}, "Options": options}
            return subprocess.CompletedProcess([], 0, json.dumps(payload), "")
        with mock.patch.object(deploy, "run_command", side_effect=inspect) as run:
            deploy._service_network(app)
        self.assertEqual(run.call_count, 2)
        invalid_network = {"Driver": "bridge", "Scope": "local", "Internal": True,
                           "Labels": {"roman.platform.app": "romandrive", "roman.platform.managed-by": "roman-infrastructure"},
                           "IPAM": {"Config": [{"Subnet": "172.30.75.0/24", "Gateway": "172.30.76.1"}]}, "Options": {}}
        with mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, json.dumps(invalid_network), "")):
            with self.assertRaisesRegex(deploy.DeploymentError, "exact registered identity and subnet"):
                deploy._ensure_stateful_web_bridge(
                    app, name=app["runtime"]["network"], subnet=app["runtime"]["network_subnet"],
                    gateway="172.30.76.1", internal=True,
                )

    def test_romandrive_network_creation_requests_two_internal_bridges(self):
        app = self.app("romandrive")
        runtime = app["runtime"]
        network_specs = [
            (runtime["network"], runtime["network_subnet"], "172.30.76.1", True, False, runtime["upload_guard_bridge"]),
            (runtime["database_network"], runtime["database_network_subnet"], "172.30.78.1", True, False, None),
        ]
        responses = []
        for name, subnet, gateway, internal, no_masquerade, bridge_name in network_specs:
            options = {"com.docker.network.bridge.enable_ip_masquerade": "false"} if no_masquerade else {}
            if bridge_name is not None:
                options["com.docker.network.bridge.name"] = bridge_name
            responses.extend([
                subprocess.CompletedProcess([], 1, "", f"Error: No such network: {name}"),
                subprocess.CompletedProcess([], 0, "created-network-id", ""),
                subprocess.CompletedProcess([], 0, json.dumps({
                    "Driver": "bridge", "Scope": "local", "Internal": internal,
                    "Labels": {"roman.platform.app": "romandrive", "roman.platform.managed-by": "roman-infrastructure"},
                    "IPAM": {"Config": [{"Subnet": subnet, "Gateway": gateway}]},
                    "Options": options,
                }), ""),
            ])
        with mock.patch.object(deploy, "run_command", side_effect=responses) as run:
            deploy._service_network(app)
        create_args = [call.args[0] for call in run.call_args_list if call.args[0][:3] == ["docker", "network", "create"]]
        self.assertEqual(len(create_args), 2)
        self.assertIn("--internal", create_args[0])
        self.assertIn("172.30.76.0/24", create_args[0])
        self.assertIn("com.docker.network.bridge.name=br-romandrive", create_args[0])
        self.assertIn("172.30.78.0/24", create_args[1])

    def test_romandrive_network_malformed_identity_fails_closed(self):
        app = self.app("romandrive")
        malformed_networks = (
            {"Driver": "bridge", "Scope": "local", "Internal": True, "Labels": {"roman.platform.app": "romandrive", "roman.platform.managed-by": "roman-infrastructure"}, "IPAM": None, "Options": {}},
            {"Driver": "bridge", "Scope": "local", "Internal": False, "Labels": {"roman.platform.app": "romandrive", "roman.platform.managed-by": "roman-infrastructure"}, "IPAM": {"Config": [{"Subnet": "172.30.76.0/24", "Gateway": "172.30.76.1"}]}, "Options": {}},
            {"Driver": "bridge", "Scope": "local", "Internal": True, "Labels": {"roman.platform.app": "romandrive", "roman.platform.managed-by": "roman-infrastructure"}, "IPAM": {"Config": [{"Subnet": "172.30.76.0/24", "Gateway": "172.30.76.254"}]}, "Options": {}},
            {"Driver": "bridge", "Scope": "local", "Internal": True, "Labels": None, "IPAM": {"Config": [{"Subnet": "172.30.76.0/24", "Gateway": "172.30.76.1"}]}, "Options": {}},
            {"Driver": "bridge", "Scope": "local", "Internal": True, "Labels": {"roman.platform.app": "romandrive", "roman.platform.managed-by": "roman-infrastructure"}, "IPAM": {"Config": [None]}, "Options": {}},
        )
        for network in malformed_networks:
            with self.subTest(network=network), \
                 mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, json.dumps(network), "")), \
                 self.assertRaisesRegex(deploy.DeploymentError, "exact registered identity and subnet"):
                deploy._ensure_stateful_web_bridge(
                    app, name=app["runtime"]["network"], subnet=app["runtime"]["network_subnet"],
                    gateway="172.30.76.1", internal=True,
                )

    def test_service_container_args_enforce_resources_secrets_and_udp_ports(self):
        app = self.app("sample-game-server")
        value = request(commit_sha=SHA)
        image = app["image_namespace"] + "@sha256:" + DIGEST
        with tempfile.TemporaryDirectory(prefix="service-volume-test-", dir="D:\\CodexTemp") as tmp:
            data_root = Path(tmp) / "data"
            with mock.patch.object(deploy, "_service_data_root", return_value=data_root), \
                 mock.patch.object(deploy.os, "chown", create=True), \
                 mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/game.env")), \
                 mock.patch.object(deploy, "_env_file_values", return_value={"SERVER_MODE": "production"}):
                args = deploy._service_container_args(app, value, image, "roman-platform-sample-game-server-aaaaaaaaaaaa")
        self.assertIn("--memory", args)
        self.assertIn("2048m", args)
        self.assertIn("--cpus", args)
        self.assertIn("--user", args)
        self.assertIn("10001:10001", args)
        self.assertIn("0.0.0.0:19132:19132/udp", args)
        self.assertTrue(any(item.startswith("type=bind,src=") and item.endswith(",dst=/data") for item in args))
        self.assertIn("--env-file", args)

    def test_scheduled_job_unit_uses_one_immutable_image_and_a_systemd_timer(self):
        app = self.app("sample-scheduled-job")
        value = request(commit_sha=SHA)
        image = app["image_namespace"] + "@sha256:" + DIGEST
        service, timer = deploy._scheduled_unit_content(app, value, image)
        self.assertIn("ExecStart=/usr/bin/docker run --rm", service)
        self.assertIn(image, service)
        self.assertIn("OnCalendar=Mon..Fri *-*-* 03:00:00 UTC", timer)
        self.assertIn("roman-platform-sample-scheduled-job.service", timer)
        self.assertNotIn("docker run --rm --restart", service)

    def test_unhealthy_service_container_is_rejected(self):
        with mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "unhealthy|running", "")):
            with self.assertRaisesRegex(deploy.DeploymentError, "failed its configured Docker health check"):
                deploy._wait_service_container("roman-platform-worker", 10)


class RomanLmsContainerPolicyTests(unittest.TestCase):
    def test_stack_request_requires_each_allowlisted_immutable_image(self):
        app = dict(APP, migration_image_namespace="ghcr.io/owner/migrator", components={
            "backend": {"image_namespace": "ghcr.io/owner/backend"},
            "frontend": {"image_namespace": "ghcr.io/owner/frontend"},
        })
        value = request(operation="deploy-stack", migration_image=f"ghcr.io/owner/migrator@sha256:{DIGEST}", images={
            "backend": f"ghcr.io/owner/backend@sha256:{DIGEST}",
            "frontend": f"ghcr.io/owner/frontend@sha256:{DIGEST}",
        })
        value.pop("image")
        config = {"applications": {"platform-smoke": app}}
        deploy.validate_request(value, config)
        for bad_images in ({"backend": value["images"]["backend"]}, {**value["images"], "frontend": "ghcr.io/owner/frontend:latest"}):
            with self.subTest(images=bad_images), self.assertRaises(deploy.DeploymentError):
                deploy.validate_request({**value, "images": bad_images}, config)

    def test_failure_test_requires_explicit_component_and_allowlisted_digest(self):
        app = dict(APP, stack_test_enabled=True, components={"backend": {"image_namespace": "ghcr.io/owner/backend"}})
        value = request(operation="test-stack", component="backend", image=f"ghcr.io/owner/backend@sha256:{DIGEST}")
        value.pop("strategy")
        config = {"applications": {"platform-smoke": app}}
        deploy.validate_request(value, config)
        for change in ({"component": "frontend"}, {"image": "ghcr.io/other/backend:latest"}):
            with self.subTest(change=change), self.assertRaises(deploy.DeploymentError):
                deploy.validate_request({**value, **change}, config)

    def test_runtime_refresh_has_no_image_or_registry_inputs_and_is_explicitly_allowlisted(self):
        app = dict(CONFIG["applications"]["romanlms-production"], runtime_refresh_enabled=True)
        config = {"applications": {app["app_id"]: app}}
        value = request(
            operation="refresh-stack",
            app_id=app["app_id"],
            environment=app["environment"],
            platform_sha="d5a4b3589c1c5057b94f7355f4f4e5f89a646ea6",
        )
        for field in ("image", "strategy", "registry_token"):
            value.pop(field)
        selected, accepted = deploy.validate_request(value, config)
        self.assertEqual(selected["app_id"], app["app_id"])
        self.assertEqual(accepted["operation"], "refresh-stack")
        with self.assertRaisesRegex(deploy.DeploymentError, "not enabled"):
            deploy.validate_request(value, {"applications": {app["app_id"]: {**app, "runtime_refresh_enabled": False}}})
        with self.assertRaisesRegex(deploy.DeploymentError, "unsupported fields"):
            deploy.validate_request({**value, "images": {}}, config)

    def test_stack_route_renders_both_components_for_one_slot(self):
        components = {
            "backend": {"route_prefix": "/lms/", "slot_ports": {"blue": 18182, "green": 18184}},
            "frontend": {"route_prefix": "/", "slot_ports": {"blue": 18181, "green": 18183}},
        }
        rendered = deploy._stack_route_content(components, "green")
        self.assertIn("location ^~ /lms/", rendered)
        self.assertIn("127.0.0.1:18184", rendered)
        self.assertIn("location /", rendered)
        self.assertIn("127.0.0.1:18183", rendered)
        self.assertNotIn("127.0.0.1:18182", rendered)
        self.assertIn("proxy_set_header Upgrade $http_upgrade", rendered)

    def test_stack_route_maps_public_api_health_path_to_backend_actuator_path(self):
        components = {
            "backend": {
                "route_prefix": "/api/",
                "slot_ports": {"blue": 18182},
                "health_path": "/actuator/health",
                "public_health_path": "/api/actuator/health",
            },
            "frontend": {"route_prefix": "/", "slot_ports": {"blue": 18181}},
        }
        rendered = deploy._stack_route_content(components, "blue")
        self.assertIn("location = /api/actuator/health", rendered)
        self.assertIn("proxy_pass http://127.0.0.1:18182/actuator/health;", rendered)
        self.assertNotIn("proxy_pass http://127.0.0.1:18182/api/actuator/health;", rendered)

    def test_stack_route_rejects_unsafe_or_ambiguous_routes(self):
        for prefix in ("/lms/;return 200;", "/missing-trailing", "/../../"):
            with self.subTest(prefix=prefix), self.assertRaises(deploy.DeploymentError):
                deploy._stack_route_content({"backend": {"route_prefix": prefix, "slot_ports": {"blue": 18182}}}, "blue")
        duplicated = {name: {"route_prefix": "/", "slot_ports": {"blue": port}} for name, port in (("one", 18181), ("two", 18182))}
        with self.assertRaises(deploy.DeploymentError):
            deploy._stack_route_content(duplicated, "blue")
        for health_path in ("/actuator/health?probe=1", "/../health"):
            components = {
                "backend": {
                    "route_prefix": "/api/",
                    "slot_ports": {"blue": 18182},
                    "health_path": health_path,
                    "public_health_path": "/api/actuator/health",
                },
                "frontend": {"route_prefix": "/", "slot_ports": {"blue": 18181}},
            }
            with self.subTest(health_path=health_path), self.assertRaisesRegex(deploy.DeploymentError, "public health route"):
                deploy._stack_route_content(components, "blue")
        invalid_public_health = {
            "backend": {
                "route_prefix": "/api/",
                "slot_ports": {"blue": 18182},
                "health_path": "/actuator/health",
                "public_health_path": "/__health/backend",
            },
            "frontend": {"route_prefix": "/", "slot_ports": {"blue": 18181}},
        }
        with self.assertRaisesRegex(deploy.DeploymentError, "public health route"):
            deploy._stack_route_content(invalid_public_health, "blue")

    def test_stack_route_uses_fixed_internal_addresses(self):
        components = {
            "backend": {"route_prefix": "/lms/", "container_port": 8080, "slot_ips": {"blue": "172.30.66.21"}},
            "frontend": {"route_prefix": "/", "container_port": 3000, "slot_ips": {"blue": "172.30.66.31"}},
        }
        rendered = deploy._stack_route_content(components, "blue")
        self.assertIn("proxy_pass http://172.30.66.21:8080;", rendered)
        self.assertIn("proxy_pass http://172.30.66.31:3000;", rendered)

    def test_flyway_info_requires_exact_version_and_no_pending_migrations(self):
        valid = {"schemaVersion": "132", "migrations": [{"version": "132", "state": "Success"}]}
        deploy._verify_flyway_info(json.dumps(valid), "132")
        invalid = [
            {"schemaVersion": "131", "migrations": [{"state": "Success"}]},
            {"schemaVersion": "132", "migrations": [{"state": "Pending"}]},
            {"schemaVersion": "132", "migrations": [{"state": "Failed"}]},
            {"schemaVersion": "132", "migrations": []},
        ]
        for report in invalid:
            with self.subTest(report=report), self.assertRaises(deploy.DeploymentError):
                deploy._verify_flyway_info(json.dumps(report), "132")
        with self.assertRaises(deploy.DeploymentError):
            deploy._verify_flyway_info("not json", "132")

    def test_flyway_info_requires_exact_approved_legacy_history(self):
        exceptions = [
            {"state": state, "category": "Repeatable", "type": "SQL", "version": "", "description": "seed dev data", "filepath": ""}
            for state in ("Deleted", "Missing")
        ]
        info = {
            "schemaVersion": "132",
            "flywayVersion": "11.14.1",
            "schemaName": "roman_lms",
            "migrations": [{"state": "Success"}, *exceptions],
        }
        deploy._verify_flyway_info(json.dumps(info), "132", exceptions, flyway_version="11.14.1", schema_name="roman_lms")
        with self.assertRaises(deploy.DeploymentError):
            deploy._verify_flyway_info(json.dumps(info), "132")
        with self.assertRaises(deploy.DeploymentError):
            deploy._verify_flyway_info(json.dumps(info), "132", exceptions[:1])
        mismatched = {**info, "migrations": [{"state": "Success"}, {**exceptions[0], "description": "unexpected migration"}, exceptions[1]]}
        with self.assertRaises(deploy.DeploymentError):
            deploy._verify_flyway_info(json.dumps(mismatched), "132", exceptions, flyway_version="11.14.1", schema_name="roman_lms")

    def test_migration_credentials_are_separate_and_bound_to_the_runtime_database(self):
        app = copy.deepcopy(CONFIG["applications"]["romanlms-production"])
        url = "jdbc:postgresql://127.0.0.1:5432/romanlms_prod"
        runtime = {"DB_URL": url, "DB_USERNAME": "romanlms_runtime", "DB_PASSWORD": "runtime-secret"}
        valid = {"DB_URL": url, "DB_USERNAME": "romanlms_migrator", "DB_PASSWORD": "migration-secret"}
        with mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/migration.env")) as secure, \
             mock.patch.object(deploy, "_env_file_values", return_value=valid):
            path, loaded = deploy._migration_database_env(app, runtime)
        self.assertEqual(path, Path("/safe/migration.env"))
        self.assertEqual(loaded, valid)
        secure.assert_called_once_with("/etc/roman-platform/romanlms-production/migration.env")

        invalid = [
            {**valid, "DB_URL": "jdbc:postgresql://other-host/other_db"},
            {**valid, "DB_USERNAME": "romanlms_runtime"},
            {**valid, "DB_USERNAME": "postgres"},
            {**valid, "DB_PASSWORD": " "},
            {**valid, "FLYWAY_LOCATIONS": "filesystem:/tmp/unapproved"},
            {key: value for key, value in valid.items() if key != "DB_PASSWORD"},
        ]
        for values in invalid:
            with self.subTest(username=values.get("DB_USERNAME"), url=values.get("DB_URL")), \
                 mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/migration.env")), \
                 mock.patch.object(deploy, "_env_file_values", return_value=values), \
                 self.assertRaises(deploy.DeploymentError):
                deploy._migration_database_env(app, runtime)

    def test_database_preflight_rejects_missing_or_invalid_connection_before_registry_access(self):
        cases = [
            {"DB_URL": "jdbc:postgresql://db/stage", "DB_USERNAME": "", "DB_PASSWORD": "secret"},
            {"DB_URL": "not-a-jdbc-url", "DB_USERNAME": "stage", "DB_PASSWORD": "secret"},
            {"DB_URL": "jdbc:postgresql://db/stage", "DB_USERNAME": "stage"},
        ]
        for values in cases:
            with self.subTest(values=values), \
                 mock.patch.object(deploy, "_secure_env_file", return_value=Path("/private/env")), \
                 mock.patch.object(deploy, "_env_file_values", return_value=values), \
                 mock.patch.object(deploy, "registry_session") as registry:
                with self.assertRaises(deploy.DeploymentError):
                    deploy._validate_database(
                        {"operation": "deploy-stack", "migration_image": "ghcr.io/example/migrator@sha256:" + DIGEST},
                        {"database_env_file": "/private/env", "database": {"migration_adapter": "flyway"},
                         "flyway_cli_version": "11.14.1", "schema_migration": None},
                    )
                registry.assert_not_called()

    def test_missing_environment_file_is_rejected(self):
        with mock.patch.object(Path, "lstat", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(deploy.DeploymentError, "unavailable"):
                deploy._secure_env_file("/private/missing.env")

    def test_container_options_use_private_network_and_root_controlled_slot_values(self):
        app = dict(
            APP,
            app_id="romanlms-phase6-backend",
            container_network="romanlms-phase6-staging",
            container_env_file="/etc/roman-platform/romanlms-phase6/runtime.env",
            container_environment_by_slot={"blue": {"PORT": "8080", "SERVER_ADDRESS": "0.0.0.0"}},
            container_tmpfs=["/tmp:rw,nosuid,nodev,noexec,size=256m,mode=1777"],
        )
        with mock.patch.object(deploy, "_secure_env_file", return_value=Path(app["container_env_file"])):
            args = deploy._container_run_args(app, "registry/app@sha256:" + DIGEST, "roman-test", "blue", 18182, SHA)
        self.assertIn("--network", args)
        self.assertEqual(args[args.index("--network") + 1], "romanlms-phase6-staging")
        self.assertIn("127.0.0.1:18182:8080", args)
        self.assertIn("--env-file", args)
        self.assertIn("PORT=8080", args)
        self.assertNotIn("host", args)

    def test_app_image_revision_tracks_caller_source_while_smoke_stays_pinned_to_platform(self):
        with mock.patch.object(deploy, "verify_image_labels") as verify:
            deploy._verify_image("image", {"commit_sha": SHA, "platform_sha": WORKFLOW_SHA}, {**APP, "image_revision_mode": "caller"}, {})
        self.assertEqual(verify.call_args.args[1], SHA)
        with mock.patch.object(deploy, "verify_image_labels") as verify:
            deploy._verify_image("image", {"commit_sha": SHA, "platform_sha": WORKFLOW_SHA}, APP, {})
        self.assertEqual(verify.call_args.args[1], WORKFLOW_SHA)


class FlywayMigrationPolicyTests(unittest.TestCase):

    def test_verified_dump_listing_accepts_the_postgres_comment_separator(self):
        header = "; Archive created at 2026-11-22 08:00:42 UTC"
        for output in (f"{header}\n", f";\n{header}\n;     TOC Entries: 8\n"):
            with self.subTest(output=output), mock.patch.object(
                deploy, "run_command", return_value=mock.Mock(returncode=0, stdout=output)
            ):
                self.assertEqual(deploy._verified_pg_dump_listing(Path("archive.dump")), output)

    def test_verified_dump_listing_rejects_failed_and_unexpected_output(self):
        for returncode, output in ((1, ";\n; Archive created at date\n"), (0, ";\n"), (0, "notice\n; Archive created at date\n")):
            with self.subTest(returncode=returncode, output=output), mock.patch.object(
                deploy, "run_command", return_value=mock.Mock(returncode=returncode, stdout=output)
            ):
                with self.assertRaisesRegex(deploy.DeploymentError, "archive integrity"):
                    deploy._verified_pg_dump_listing(Path("archive.dump"))

    def setUp(self):
        self.app = copy.deepcopy(CONFIG["applications"]["romanlms-production"])
        self.exceptions = self.app["flyway_history_exceptions"]
        self.plan = deploy.ForwardMigrationPlan(
            "132", "133",
            (("133", "V133__tesda_lamr_report_settings.sql", "tesda lamr report settings", 850684505),),
            "f" * 64,
        )
        self.pending_info = {
            "schemaVersion": "132",
            "flywayVersion": "11.14.1",
            "schemaName": "roman_lms",
            "warnings": None,
            "migrations": [
                {
                    "state": "Success", "category": "Versioned", "type": "SQL", "version": "132",
                    "description": "chat attachments and reactions",
                    "filepath": "/flyway/sql/V132__chat_attachments_and_reactions.sql",
                    "checksum": 339539790,
                },
                *copy.deepcopy(self.exceptions),
                {
                    "state": "Pending",
                    "category": "Versioned",
                    "type": "SQL",
                    "version": "133",
                    "description": "tesda lamr report settings",
                    "filepath": "/flyway/sql/V133__tesda_lamr_report_settings.sql",
                    "checksum": 850684505,
                },
            ],
        }

    def _bound_plan(self, request_value, database_values):
        fingerprint = deploy._release_plan_fingerprint(
            self.plan, request_value, self.app, database_values,
        )
        return deploy.ForwardMigrationPlan(
            self.plan.source_version,
            self.plan.target_version,
            self.plan.pending,
            self.plan.fingerprint,
            self.plan.history,
            fingerprint,
        )

    def test_multiple_pending_migrations_are_ordered_and_dynamically_targeted(self):
        deploy._verify_flyway_migration_plan(
            json.dumps(self.pending_info),
            self.app,
            self.exceptions,
            flyway_version="11.14.1",
            schema_name="roman_lms",
        )
        rejected = []
        wrong_path = copy.deepcopy(self.pending_info)
        wrong_path["migrations"][-1]["filepath"] = "/tmp/V133__tesda_lamr_report_settings.sql"
        rejected.append(wrong_path)
        wrong_source = copy.deepcopy(self.pending_info)
        wrong_source["schemaVersion"] = "131"
        rejected.append(wrong_source)
        duplicate_version = copy.deepcopy(self.pending_info)
        duplicate_version["migrations"].append({**duplicate_version["migrations"][-1], "version": "133"})
        rejected.append(duplicate_version)
        out_of_order = copy.deepcopy(self.pending_info)
        out_of_order["migrations"].append({**out_of_order["migrations"][-1], "version": "132.5"})
        rejected.append(out_of_order)
        unapproved_state = copy.deepcopy(self.pending_info)
        unapproved_state["migrations"].append({"state": "Failed", "version": "129"})
        rejected.append(unapproved_state)
        above_target = copy.deepcopy(self.pending_info)
        above_target["migrations"][-1]["state"] = "Above Target"
        rejected.append(above_target)
        for report in rejected:
            with self.subTest(report=report), self.assertRaises(deploy.DeploymentError):
                deploy._verify_flyway_migration_plan(json.dumps(report), self.app, self.exceptions)

        multi = copy.deepcopy(self.pending_info)
        multi["migrations"].append({
            "state": "Pending", "category": "Versioned", "type": "SQL", "version": "134",
            "description": "gds simulator tables", "filepath": "/flyway/sql/V134__gds_simulator_tables.sql",
            "checksum": 123456789,
        })
        plan = deploy._verify_flyway_migration_plan(json.dumps(multi), self.app, self.exceptions)
        self.assertEqual(plan.source_version, "132")
        self.assertEqual(plan.target_version, "134")
        self.assertEqual([row[0] for row in plan.pending], ["133", "134"])
        changed_checksum = copy.deepcopy(self.pending_info)
        changed_checksum["migrations"][-1]["checksum"] = 123
        changed_plan = deploy._verify_flyway_migration_plan(json.dumps(changed_checksum), self.app, self.exceptions)
        self.assertNotEqual(plan.fingerprint, changed_plan.fingerprint)

    def test_deploy_preflight_recognizes_only_the_exact_pending_plan(self):
        request_value = {
            "operation": "deploy-stack",
            "commit_sha": SHA,
            "platform_sha": WORKFLOW_SHA,
            "migration_image": "registry/migrator@sha256:" + DIGEST,
            "release": {"run_id": "123", "run_attempt": "1", "actor": "RomanYsrael-cmd"},
        }
        commands = [
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, json.dumps(self.pending_info), ""),
            subprocess.CompletedProcess([], 0, "[]", ""),
        ]
        with mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/database.env")), \
             mock.patch.object(deploy, "_env_file_values", return_value={
                 "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                 "DB_USERNAME": "roman_app",
                 "DB_PASSWORD": "local-test-secret",
             }), mock.patch.object(deploy, "_migration_database_env", return_value=(Path("/safe/migration.env"), {
                 "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                 "DB_USERNAME": "romanlms_migrator",
                 "DB_PASSWORD": "local-migration-secret",
             })), mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=commands), \
             mock.patch.object(deploy, "_bind_flyway_plan_checksums", side_effect=lambda info, history, image, app, env, **kwargs: info), \
             mock.patch.object(deploy, "_verify_image"), mock.patch.object(deploy, "_append_audit"), \
             mock.patch.object(deploy, "_read_state", return_value={}), mock.patch.object(deploy, "_write_metrics"):
            result = deploy._validate_database(request_value, self.app, allow_pending_migration=True)
        self.assertTrue(result["migration_pending"])
        self.assertRegex(result["migration_plan"]["release_fingerprint"], r"^[0-9a-f]{64}$")

        commands[2] = subprocess.CompletedProcess([], 0, json.dumps({
            **self.pending_info,
            "migrations": [self.pending_info["migrations"][0], *self.exceptions],
        }), "")
        with mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/database.env")), \
             mock.patch.object(deploy, "_env_file_values", return_value={
                 "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                 "DB_USERNAME": "roman_app",
                 "DB_PASSWORD": "local-test-secret",
             }), mock.patch.object(deploy, "_migration_database_env", return_value=(Path("/safe/migration.env"), {
                 "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                 "DB_USERNAME": "romanlms_migrator",
                 "DB_PASSWORD": "local-migration-secret",
             })), mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=commands), \
             mock.patch.object(deploy, "_bind_flyway_plan_checksums", side_effect=lambda info, history, image, app, env, **kwargs: info), \
             mock.patch.object(deploy, "_verify_image"), mock.patch.object(deploy, "_append_audit"), \
             mock.patch.object(deploy, "_read_state", return_value={}), mock.patch.object(deploy, "_write_metrics"):
            result = deploy._validate_database(request_value, self.app, allow_pending_migration=True)
        self.assertFalse(result["migration_pending"])

    def test_stable_schema_only_reads_applied_artifacts_when_recovery_requests_them(self):
        entry = copy.deepcopy(self.pending_info["migrations"][0])
        filename = entry["filepath"].rsplit("/", 1)[-1]
        report = {
            "schemaVersion": "132",
            "flywayVersion": "11.14.1",
            "schemaName": "roman_lms",
            "warnings": None,
            "migrations": [entry],
        }
        history = [{
            "version": entry["version"],
            "description": entry["description"],
            "type": entry["type"],
            "script": filename,
            "success": True,
            "checksum": entry["checksum"],
        }]
        image = "registry/migrator@sha256:" + DIGEST
        hashes = {filename: "a" * 64}
        with mock.patch.object(
            deploy,
            "_flyway_image_artifacts",
            return_value=({filename: entry["checksum"]}, hashes),
        ) as inspect_artifacts:
            artifacts = {}
            bound = deploy._bind_flyway_plan_checksums(
                json.dumps(report),
                json.dumps(history),
                image,
                self.app,
                artifact_sha256_out=artifacts,
                include_applied_artifacts=True,
            )
        inspect_artifacts.assert_called_once()
        self.assertEqual(artifacts, hashes)
        self.assertEqual(json.loads(bound)["migrations"][0]["checksum"], entry["checksum"])

        with mock.patch.object(deploy, "_flyway_image_artifacts") as inspect_artifacts:
            artifacts = {}
            deploy._bind_flyway_plan_checksums(
                json.dumps(report), json.dumps(history), image, self.app,
                artifact_sha256_out=artifacts,
            )
        inspect_artifacts.assert_not_called()
        self.assertEqual(artifacts, {})

    def test_database_preflight_never_runs_unapproved_flyway_commands(self):
        request_value = {"migration_image": "registry/migrator@sha256:" + DIGEST}
        args = deploy._flyway_container_args(request_value, self.app, Path("/safe/database.env"), "migrate", migration_plan=self.plan)
        self.assertIn("--read-only", args)
        self.assertIn("--cap-drop", args)
        self.assertEqual(args[args.index("--env") + 1], "FLYWAY_CLI_VERSION=11.14.1")
        self.assertIn("MIGRATION_TARGET_VERSION=133", args)
        self.assertEqual(args[-2:], [request_value["migration_image"], "migrate"])
        self.assertIn("FLYWAY_SCHEMA=roman_lms", args)
        validate_args = deploy._flyway_container_args(request_value, self.app, Path("/safe/database.env"), "validate")
        self.assertNotIn("MIGRATION_EXECUTION_ROLE=romanlms_app", validate_args)
        history_args = deploy._flyway_container_args(request_value, self.app, Path("/safe/database.env"), "history")
        self.assertEqual(history_args[-2:], [request_value["migration_image"], "history"])
        with self.assertRaises(deploy.DeploymentError):
            deploy._flyway_container_args(request_value, self.app, Path("/safe/database.env"), "repair")

    def test_migration_uses_a_release_scoped_container_and_removes_it_after_timeout(self):
        request_value = {
            "commit_sha": SHA,
            "platform_sha": WORKFLOW_SHA,
            "migration_image": "registry/migrator@sha256:" + DIGEST,
            "release": {"run_id": "123", "run_attempt": "2", "actor": "RomanYsrael-cmd"},
        }
        migration_values = {
            "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
            "DB_USERNAME": "romanlms_migrator",
            "DB_PASSWORD": "migration-secret",
        }
        bound_plan = self._bound_plan(request_value, migration_values)
        migration_container = "roman-platform-migration-romanlms-production-123-2"
        missing = subprocess.CompletedProcess([], 1, "", f"Error: No such object: {migration_container}")
        with mock.patch.object(deploy, "run_command", side_effect=[
            missing,
            subprocess.CompletedProcess([], 0, "migrated", ""),
        ]) as run, mock.patch.object(deploy, "_append_audit"):
            deploy._run_approved_migration(request_value, self.app, Path("/safe/migration.env"), {
                "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                "DB_USERNAME": "romanlms_migrator",
                "DB_PASSWORD": "migration-secret",
            }, bound_plan)
        self.assertIn("--name", run.call_args_list[1].args[0])
        self.assertIn(migration_container, run.call_args_list[1].args[0])
        command_args = run.call_args_list[1].args[0]
        self.assertEqual(Path(command_args[command_args.index("--env-file") + 1]), Path("/safe/migration.env"))
        self.assertEqual(run.call_args_list[1].kwargs["redactions"], (
            "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "romanlms_migrator", "migration-secret",
        ))

        with mock.patch.object(deploy, "run_command", side_effect=[
            missing,
            deploy.DeploymentError("migration command timed out"),
            subprocess.CompletedProcess([], 0, "removed", ""),
            missing,
        ]) as run, mock.patch.object(deploy, "_append_audit"):
            with self.assertRaisesRegex(deploy.MigrationOutcomeUnknown, "outcome is unknown"):
                deploy._run_approved_migration(request_value, self.app, Path("/safe/migration.env"), {
                    "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                    "DB_USERNAME": "romanlms_migrator",
                    "DB_PASSWORD": "migration-secret",
                }, bound_plan)
        self.assertEqual(run.call_args_list[2].args[0][:4], ["docker", "rm", "--force", migration_container])

        with mock.patch.object(deploy, "run_command", side_effect=[
            missing,
            subprocess.CompletedProcess([], 1, "", "migration exited with an error"),
            subprocess.CompletedProcess([], 0, "removed", ""),
            missing,
        ]) as run, mock.patch.object(deploy, "_append_audit"):
            with self.assertRaisesRegex(deploy.MigrationOutcomeUnknown, "migration failure"):
                deploy._run_approved_migration(request_value, self.app, Path("/safe/migration.env"), {
                    "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                    "DB_USERNAME": "romanlms_migrator",
                    "DB_PASSWORD": "migration-secret",
                }, bound_plan)
        self.assertEqual(run.call_args_list[2].args[0][:4], ["docker", "rm", "--force", migration_container])

    def test_migration_plan_rejects_a_different_release_or_database_binding(self):
        request_value = {
            "commit_sha": SHA,
            "platform_sha": WORKFLOW_SHA,
            "migration_image": "registry/migrator@sha256:" + DIGEST,
            "release": {"run_id": "123", "run_attempt": "1", "actor": "RomanYsrael-cmd"},
        }
        migration_values = {
            "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
            "DB_USERNAME": "romanlms_migrator",
            "DB_PASSWORD": "migration-secret",
        }
        bound_plan = self._bound_plan(request_value, migration_values)
        alternatives = (
            ({**request_value, "commit_sha": "e" * 40}, migration_values),
            ({**request_value, "migration_image": "registry/migrator@sha256:" + "d" * 64}, migration_values),
            (request_value, {**migration_values, "DB_URL": "jdbc:postgresql://127.0.0.1:5432/other_db"}),
        )
        for changed_request, changed_database in alternatives:
            with self.subTest(request=changed_request, database=changed_database), \
                 mock.patch.object(deploy, "run_command") as run:
                with self.assertRaisesRegex(deploy.DeploymentError, "not bound to this exact release"):
                    deploy._run_approved_migration(
                        changed_request, self.app, Path("/safe/migration.env"), changed_database, bound_plan,
                    )
                run.assert_not_called()

        with self.assertRaisesRegex(deploy.DeploymentError, "credentials must use"):
            deploy._release_plan_fingerprint(
                self.plan,
                request_value,
                self.app,
                {**migration_values, "DB_URL": "jdbc:postgresql://migrator:secret@127.0.0.1:5432/romanlms_prod"},
            )

    def test_unconfirmed_migration_container_cleanup_marks_the_outcome_unknown(self):
        request_value = {
            "commit_sha": SHA,
            "platform_sha": WORKFLOW_SHA,
            "migration_image": "registry/migrator@sha256:" + DIGEST,
            "release": {"run_id": "123", "run_attempt": "2", "actor": "RomanYsrael-cmd"},
        }
        migration_values = {
            "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
            "DB_USERNAME": "romanlms_migrator",
            "DB_PASSWORD": "migration-secret",
        }
        bound_plan = self._bound_plan(request_value, migration_values)
        migration_container = "roman-platform-migration-romanlms-production-123-2"
        missing = subprocess.CompletedProcess([], 1, "", f"Error: No such object: {migration_container}")
        with mock.patch.object(deploy, "run_command", side_effect=[
            missing,
            deploy.DeploymentError("migration command timed out"),
            deploy.DeploymentError("docker daemon unavailable"),
        ]), mock.patch.object(deploy, "_append_audit"):
            with self.assertRaises(deploy.MigrationOutcomeUnknown):
                deploy._run_approved_migration(request_value, self.app, Path("/safe/migration.env"), {
                    "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                    "DB_USERNAME": "romanlms_migrator",
                    "DB_PASSWORD": "migration-secret",
                }, bound_plan)

        with mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "running", "")), \
             mock.patch.object(deploy, "_append_audit"):
            with self.assertRaises(deploy.MigrationOutcomeUnknown):
                deploy._run_approved_migration(request_value, self.app, Path("/safe/migration.env"), {
                    "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                    "DB_USERNAME": "romanlms_migrator",
                    "DB_PASSWORD": "migration-secret",
                }, bound_plan)

        with mock.patch.object(deploy, "run_command", side_effect=deploy.DeploymentError("docker daemon unavailable")), \
             mock.patch.object(deploy, "_append_audit"):
            with self.assertRaises(deploy.MigrationOutcomeUnknown):
                deploy._run_approved_migration(request_value, self.app, Path("/safe/migration.env"), {
                    "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
                    "DB_USERNAME": "romanlms_migrator",
                    "DB_PASSWORD": "migration-secret",
                }, bound_plan)

    def test_fresh_full_backup_is_required_and_its_identity_is_audited(self):
        request_value = {"commit_sha": SHA, "release": {"run_id": "123", "actor": "RomanYsrael-cmd"}}
        evidence = [{
            "name": "roman-platform",
            "backup": [{
                "type": "full",
                "label": "20261119-010203F",
                "timestamp": {"start": 1000, "stop": 1001},
            }],
        }]
        with mock.patch.object(deploy, "_secure_pgbackrest_config", return_value=Path("/secure/pgbackrest.conf")), \
             mock.patch.object(deploy, "run_command", side_effect=[
                 subprocess.CompletedProcess([], 0, "", ""),
                 subprocess.CompletedProcess([], 0, json.dumps(evidence), ""),
                 subprocess.CompletedProcess([], 0, "verified", ""),
             ]) as run, mock.patch.object(deploy, "time") as clock, mock.patch.object(deploy, "_append_audit") as audit:
            clock.time.return_value = 1000
            label = deploy._create_verified_production_backup(self.app, request_value, self.plan)
        self.assertEqual(label, "20261119-010203F")
        self.assertIn("--type=full", run.call_args_list[0].args[0])
        self.assertEqual(run.call_args_list[0].args[0][-1], "backup")
        self.assertEqual(run.call_args_list[2].args[0][-2:], ["--set=20261119-010203F", "verify"])
        self.assertIn("database-backup", audit.call_args.args[1]["operation"])

        with mock.patch.object(deploy, "_secure_pgbackrest_config", return_value=Path("/secure/pgbackrest.conf")), \
             mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 1, "", "corrupt backup")) as verify:
            with self.assertRaisesRegex(deploy.DeploymentError, "integrity verification failed"):
                deploy._verify_production_backup_integrity(self.app, "20261119-010203F")
        self.assertEqual(verify.call_args.args[0][-2:], ["--set=20261119-010203F", "verify"])

        stale = [{"name": "roman-platform", "backup": [{
            "type": "full", "label": "20261118-010203F",
            "timestamp": {"start": 900, "stop": 901},
        }]}]
        with mock.patch.object(deploy, "_secure_pgbackrest_config", return_value=Path("/secure/pgbackrest.conf")), \
             mock.patch.object(deploy, "run_command", side_effect=[
                 subprocess.CompletedProcess([], 0, "", ""),
                 subprocess.CompletedProcess([], 0, json.dumps(stale), ""),
             ]), mock.patch.object(deploy.time, "time", return_value=1000), mock.patch.object(deploy, "_append_audit"):
            with self.assertRaisesRegex(deploy.DeploymentError, "could not be verified"):
                deploy._create_verified_production_backup(self.app, request_value, self.plan)

    def test_database_writer_check_uses_the_app_role_without_exposing_password(self):
        values = {
            "DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod",
            "DB_USERNAME": "roman_app",
            "DB_PASSWORD": "local-test-secret",
        }
        with mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "0\n", "")) as run:
            deploy._assert_no_application_writers(self.app, values)
        args = run.call_args.args[0]
        self.assertTrue(any("usename IN ('romanlms_app')" in arg for arg in args))
        self.assertNotIn("app_user=roman_app", args)
        self.assertNotIn(values["DB_PASSWORD"], args)
        with mock.patch.object(deploy, "run_command") as run:
            bad_policy = copy.deepcopy(self.app)
            bad_policy["schema_migration"]["writer_usernames"] = ["bad'role"]
            with self.assertRaises(deploy.DeploymentError):
                deploy._assert_no_application_writers(bad_policy, values)
        run.assert_not_called()


class StackDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.route = root / "route.conf"
        self.route.write_text("return 503;\n", encoding="utf-8")
        self.state = root / "state.json"
        self.app = dict(APP, app_id="test-stack", state_file=str(self.state), route_file=str(self.route),
                        container_network="private-stack", network_subnet="172.30.66.0/24", private_listener_port=18081, container_publish=False, components={
            "backend": {"route_prefix": "/lms/", "container_port": 8080, "slot_ips": {"blue": "172.30.66.21", "green": "172.30.66.22"}, "route_health_url": "http://127.0.0.1:18081/lms/actuator/health"},
            "frontend": {"route_prefix": "/", "container_port": 3000, "slot_ips": {"blue": "172.30.66.31", "green": "172.30.66.32"}, "route_health_url": "http://127.0.0.1:18081/"},
        })
        self.request = request(operation="deploy-stack", images={"backend": "image-b", "frontend": "image-f"}, migration_image="migration")

    @staticmethod
    def _database_status(*, pending=False, schema_version="132"):
        rows = (("133", "V133__tesda_lamr_report_settings.sql", "tesda lamr report settings", 850684505),) if pending else ()
        target = "133" if pending else schema_version
        plan = deploy.ForwardMigrationPlan("132" if pending else schema_version, target, rows, "d" * 64)
        return {
            "migration_pending": pending,
            "schema_version": schema_version,
            "migration_target_version": target,
            "migration_plan": deploy._migration_plan_data(plan),
        }

    def _active_release_with_backend(self):
        old_sha = "d" * 40
        components = {}
        for name in self.app["components"]:
            component_app = deploy._stack_component_app(self.app, name)
            components[name] = {
                "slot": "green",
                "commit_sha": old_sha,
                "container": deploy._container_name(component_app, "green", old_sha),
                "image": f"retained-{name}",
            }
        return {
            "app_id": self.app["app_id"],
            "slot": "green",
            "commit_sha": old_sha,
            "platform_sha": WORKFLOW_SHA,
            "schema_version": "132",
            "migration_image": "ghcr.io/romanysrael-cmd/romanlms-prod-migrator@sha256:" + DIGEST,
            "components": components,
        }

    def _configure_v133_migration(self):
        production = CONFIG["applications"]["romanlms-production"]
        self.app["schema_migration"] = copy.deepcopy(production["schema_migration"])
        self.app["production_backup"] = copy.deepcopy(production["production_backup"])
        self.app["database"] = copy.deepcopy(production["database"])

    def _v153_compatibility_case(self):
        active = self._active_release_with_backend()
        active["schema_version"] = "152"
        active_sha = active["commit_sha"]
        applied = {
            "version": "153",
            "script": "V153__control_plane_service_token_replay_runtime_grant.sql",
            "checksum": 1851410206,
            "sha256": "1" * 64,
        }
        pending = [{
            "version": "154",
            "script": "V154__gds_runtime_minimum_table_and_sequence_grants.sql",
            "checksum": -1067200834,
            "sha256": "2" * 64,
        }]
        evidence = {
            "id": "test-v152-v153-v154-grant-only",
            "recorded_schema_version": "152",
            "observed_schema_version": "153",
            "target_schema_version": "154",
            "target_commit_sha": SHA,
            "target_platform_sha": WORKFLOW_SHA,
            "effect": "grant-only",
            "applied_migration": applied,
            "pending_migrations": pending,
            "retained_release": {
                "commit_sha": active_sha,
                "platform_sha": active["platform_sha"],
                "migration_image": active["migration_image"],
                "components": {name: row["image"] for name, row in active["components"].items()},
            },
        }
        self.app["schema_compatibility_evidence"] = [evidence]
        request_value = copy.deepcopy(self.request)
        request_value.update({
            "commit_sha": SHA,
            "platform_sha": WORKFLOW_SHA,
            "migration_image": "ghcr.io/owner/migrator@sha256:" + DIGEST,
        })
        applied_row = (
            "Success", "Versioned", "SQL", "153", "control plane service token replay runtime grant",
            "/flyway/sql/" + applied["script"], applied["checksum"],
        )
        pending_row = (
            "Pending", "Versioned", "SQL", "154", "gds runtime minimum table and sequence grants",
            "/flyway/sql/" + pending[0]["script"], pending[0]["checksum"],
        )
        plan = deploy.ForwardMigrationPlan(
            "153", "154", (("154", pending[0]["script"], "gds runtime minimum table and sequence grants", pending[0]["checksum"]),),
            "d" * 64, (applied_row, pending_row), "e" * 64,
        )
        status = {
            "migration_pending": True,
            "schema_version": "153",
            "migration_target_version": "154",
            "migration_plan": deploy._migration_plan_data(plan),
            "migration_artifact_sha256": {applied["script"]: applied["sha256"], pending[0]["script"]: pending[0]["sha256"]},
        }
        return active, request_value, evidence, plan, status

    def _post_migration_activation_case(self):
        self._configure_v133_migration()
        active, request_value, evidence, original_plan, original_status = self._v153_compatibility_case()
        previous = copy.deepcopy(active)
        previous["slot"] = "blue"
        for name, component in previous["components"].items():
            component["slot"] = "blue"
            component["container"] = deploy._container_name(
                deploy._stack_component_app(self.app, name), "blue", previous["commit_sha"],
            )
        request_value["release"]["run_id"] = "recovery-attempt-current"
        original_request = copy.deepcopy(request_value)
        original_request["release"]["run_id"] = "46086844914"
        original_request["release"]["run_attempt"] = 1
        original_reconciliation = deploy._schema_reconciliation_event(
            self.app, evidence, active, original_plan, original_request,
        )
        applied, pending = original_plan.history
        applied_target = ("Success", *pending[1:])
        plan = deploy.ForwardMigrationPlan("154", "154", (), "f" * 64, (applied, applied_target), "c" * 64)
        backup = {
            "operation": "database-backup", "outcome": "success", "backup_type": "full",
            "backup_label": "20261128-002225F", "schema_source_version": "153",
            "schema_target_version": "154", "migration_plan_fingerprint": original_plan.fingerprint,
            "pending_migrations": ["154"], "commit_sha": request_value["commit_sha"],
            "workflow_run_id": "46086844914", "actor": "RomanYsrael-cmd",
        }
        approved_pending = original_plan.pending[0]
        migration_common = {
            "operation": "database-migration", "commit_sha": request_value["commit_sha"],
            "workflow_run_id": "46086844914", "actor": "RomanYsrael-cmd",
            "schema_source_version": "153", "schema_target_version": "154",
            "migration_plan_fingerprint": original_plan.fingerprint,
            "release_binding_fingerprint": original_plan.release_fingerprint,
            "migration_image": request_value["migration_image"],
            "pending_migrations": [{
                "version": approved_pending[0],
                "script": approved_pending[1],
                "description": approved_pending[2],
                "checksum": approved_pending[3],
            }],
            "workflow_run_attempt": "1",
        }
        migration_started = {**migration_common, "outcome": "started"}
        migration_success = {**migration_common, "outcome": "success"}
        migration_verified = {
            **{k: v for k, v in migration_common.items() if k != "migration_image" and k != "pending_migrations"},
            "outcome": "verified", "backup_label": backup["backup_label"],
            "pending_migrations": ["154"],
            "schema_reconciliation_id": original_reconciliation["reconciliation_id"],
        }
        deploy_started = {
            "operation": "deploy-stack", "outcome": "started", "commit_sha": request_value["commit_sha"],
            "images": original_reconciliation["target_images"], "platform_sha": request_value["platform_sha"],
            "slot": "blue", "workflow_run_id": "46086844914", "actor": "RomanYsrael-cmd",
            "schema_reconciliation_id": original_reconciliation["reconciliation_id"],
        }
        deploy_failed = {
            "operation": "deploy-stack", "outcome": "failure", "commit_sha": request_value["commit_sha"],
            "workflow_run_id": "46086844914",
            "error": "The database migrated forward; the retained backend remains stopped until a compatible fix-forward release or approved restore is available.",
        }
        events = [
            original_reconciliation, backup, migration_started, migration_success,
            migration_verified, deploy_started, deploy_failed,
        ]
        return active, previous, request_value, evidence, plan, original_status["migration_artifact_sha256"], events

    def test_schema_compatibility_evidence_is_exact_repeatable_and_does_not_rewrite_history(self):
        active, request_value, _, plan, status = self._v153_compatibility_case()
        original = copy.deepcopy(active)
        first = deploy._schema_compatibility_match(
            self.app, active, None, plan, status["migration_artifact_sha256"], request_value,
        )
        second = deploy._schema_compatibility_match(
            self.app, active, None, plan, status["migration_artifact_sha256"], request_value,
        )
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(active, original)
        previous = copy.deepcopy(active)
        previous["slot"] = "blue"
        for name, component in previous["components"].items():
            component["slot"] = "blue"
            component["container"] = deploy._container_name(
                deploy._stack_component_app(self.app, name), "blue", previous["commit_sha"],
            )
        self.assertEqual(
            deploy._schema_compatibility_match(
                self.app, active, previous, plan, status["migration_artifact_sha256"], request_value,
            )["id"],
            first["id"],
        )
        previous["components"]["backend"]["image"] = "different-image"
        with self.assertRaises(deploy.DeploymentError):
            deploy._schema_compatibility_match(
                self.app, active, previous, plan, status["migration_artifact_sha256"], request_value,
            )
        previous["components"]["backend"]["image"] = active["components"]["backend"]["image"]
        previous["components"]["backend"]["container"] = "unexpected-previous-container"
        with self.assertRaises(deploy.DeploymentError):
            deploy._schema_compatibility_match(
                self.app, active, previous, plan, status["migration_artifact_sha256"], request_value,
            )

    def test_schema_compatibility_rejects_missing_or_mismatched_evidence(self):
        active, request_value, _, plan, status = self._v153_compatibility_case()
        cases = []
        no_policy = copy.deepcopy(self.app)
        no_policy.pop("schema_compatibility_evidence")
        cases.append((no_policy, active, plan, status["migration_artifact_sha256"], request_value))
        changed_history = list(plan.history)
        changed_history[0] = (*changed_history[0][:-1], changed_history[0][-1] + 1)
        checksum_plan = deploy.ForwardMigrationPlan(plan.source_version, plan.target_version, plan.pending, plan.fingerprint, tuple(changed_history), plan.release_fingerprint)
        cases.append((self.app, active, checksum_plan, status["migration_artifact_sha256"], request_value))
        cases.append((self.app, active, plan, {**status["migration_artifact_sha256"], "V153__control_plane_service_token_replay_runtime_grant.sql": "f" * 64}, request_value))
        wrong_active = copy.deepcopy(active)
        wrong_active["components"]["backend"]["image"] = "retagged-image"
        cases.append((self.app, wrong_active, plan, status["migration_artifact_sha256"], request_value))
        wrong_request = copy.deepcopy(request_value)
        wrong_request["commit_sha"] = "f" * 40
        cases.append((self.app, active, plan, status["migration_artifact_sha256"], wrong_request))
        extra_pending = deploy.ForwardMigrationPlan(
            "153", "155", (("155", "V155__unexpected.sql", "unexpected", 15),),
            plan.fingerprint, plan.history, plan.release_fingerprint,
        )
        cases.append((self.app, active, extra_pending, status["migration_artifact_sha256"], request_value))
        for app, release, candidate_plan, hashes, candidate_request in cases:
            with self.subTest(target=candidate_plan.target_version, active=release.get("commit_sha")):
                with self.assertRaises(deploy.DeploymentError):
                    deploy._schema_compatibility_match(app, release, None, candidate_plan, hashes, candidate_request)

    def test_failed_activation_can_resume_only_from_verified_audit_and_current_flyway_history(self):
        active, previous, request_value, evidence, plan, hashes, events = self._post_migration_activation_case()
        with mock.patch.object(deploy, "_read_deployment_audit_events", return_value=events):
            proof = deploy._post_migration_activation_evidence(
                self.app, active, previous, plan, hashes, request_value,
            )
        self.assertEqual(proof["evidence"]["id"], evidence["id"])
        self.assertEqual(proof["migration_run_id"], "46086844914")
        self.assertEqual(proof["reconciliation"]["target_schema_version"], "154")

    def test_failed_activation_recovery_denies_missing_or_superseded_evidence(self):
        active, previous, request_value, _, plan, hashes, events = self._post_migration_activation_case()
        cases = []
        no_evidence = copy.deepcopy(self.app)
        no_evidence.pop("schema_compatibility_evidence")
        cases.append((no_evidence, active, previous, plan, hashes, events))
        changed_history = list(plan.history)
        changed_history[1] = (*changed_history[1][:-1], changed_history[1][-1] + 1)
        bad_checksum_plan = deploy.ForwardMigrationPlan(
            plan.source_version, plan.target_version, plan.pending, plan.fingerprint,
            tuple(changed_history), plan.release_fingerprint,
        )
        cases.append((self.app, active, previous, bad_checksum_plan, hashes, events))
        cases.append((self.app, active, previous, plan, hashes, events[:-1]))
        superseded = [*events, {
            "operation": "deploy-stack", "outcome": "success",
            "commit_sha": request_value["commit_sha"], "workflow_run_id": "later-run",
        }]
        cases.append((self.app, active, previous, plan, hashes, superseded))
        wrong_image = copy.deepcopy(active)
        wrong_image["components"]["backend"]["image"] = "retagged"
        cases.append((self.app, wrong_image, previous, plan, hashes, events))
        wrong_request = copy.deepcopy(request_value)
        wrong_request["commit_sha"] = "f" * 40
        cases.append((self.app, active, previous, plan, hashes, events, wrong_request))

        for case in cases:
            app, release, prior, candidate_plan, artifact_hashes, audit = case[:6]
            candidate_request = case[6] if len(case) == 7 else request_value
            with self.subTest(run_id=candidate_request["release"]["run_id"]):
                with mock.patch.object(deploy, "_read_deployment_audit_events", return_value=audit):
                    with self.assertRaises(deploy.DeploymentError):
                        deploy._post_migration_activation_evidence(
                            app, release, prior, candidate_plan, artifact_hashes, candidate_request,
                        )

    def test_failed_activation_recovery_allows_audited_failed_retries_but_not_duplicate_open_attempts(self):
        active, previous, request_value, _, plan, hashes, events = self._post_migration_activation_case()
        retry_run = "recovery-attempt-previous"
        retry_events = [*events,
            {"operation": "schema-activation-recovery", "outcome": "verified-compatible", "workflow_run_id": retry_run},
            {"operation": "database-backup", "outcome": "success", "workflow_run_id": retry_run},
            {"operation": "deploy-stack", "outcome": "started", "commit_sha": request_value["commit_sha"], "workflow_run_id": retry_run},
            {"operation": "deploy-stack", "outcome": "failure", "commit_sha": request_value["commit_sha"], "workflow_run_id": retry_run},
        ]
        with mock.patch.object(deploy, "_read_deployment_audit_events", return_value=retry_events):
            deploy._post_migration_activation_evidence(self.app, active, previous, plan, hashes, request_value)

        open_retry = retry_events[:-1]
        with mock.patch.object(deploy, "_read_deployment_audit_events", return_value=open_retry):
            with self.assertRaisesRegex(deploy.DeploymentError, "unique audited failure completion"):
                deploy._post_migration_activation_evidence(self.app, active, previous, plan, hashes, request_value)

    def test_failed_activation_recovery_binds_active_readiness_diagnostics_to_the_same_target(self):
        active, previous, request_value, _, plan, hashes, events = self._post_migration_activation_case()
        retry_run = "46092550354"
        readiness_failure = {
            "operation": "deploy-stack", "outcome": "active-readiness-failed",
            "active_commit_sha": active["commit_sha"], "workflow_run_id": retry_run,
            "actor": "RomanYsrael-cmd",
        }
        recovery_denial = {
            "operation": "schema-activation-recovery", "outcome": "denied",
            "workflow_run_id": retry_run, "target_commit_sha": request_value["commit_sha"],
            "target_platform_sha": request_value["platform_sha"],
            "observed_schema_version": plan.source_version, "target_schema_version": plan.target_version,
            "migration_plan_fingerprint": plan.fingerprint, "actor": "RomanYsrael-cmd",
        }
        failed_completion = {
            "operation": "deploy-stack", "outcome": "failure", "workflow_run_id": retry_run,
            "commit_sha": request_value["commit_sha"], "actor": "RomanYsrael-cmd",
        }
        legacy_audit = [*events, readiness_failure, recovery_denial, failed_completion]
        with mock.patch.object(deploy, "_read_deployment_audit_events", return_value=legacy_audit):
            deploy._post_migration_activation_evidence(self.app, active, previous, plan, hashes, request_value)

        # The current controller records the exact authenticated target on the
        # readiness diagnostic, so the in-flight attempt can validate its own audit.
        bound_readiness_failure = {
            **readiness_failure,
            "workflow_run_id": request_value["release"]["run_id"],
            "target_commit_sha": request_value["commit_sha"],
            "target_platform_sha": request_value["platform_sha"],
            "observed_schema_version": plan.source_version,
            "target_schema_version": plan.target_version,
            "migration_plan_fingerprint": plan.fingerprint,
            "release_binding_fingerprint": plan.release_fingerprint,
        }
        with mock.patch.object(
            deploy, "_read_deployment_audit_events", return_value=[*events, bound_readiness_failure],
        ):
            deploy._post_migration_activation_evidence(
                self.app, active, previous, plan, hashes, request_value,
            )

        mismatched_denial = {**recovery_denial, "target_platform_sha": "f" * 40}
        mismatched_audit = [*events, readiness_failure, mismatched_denial, failed_completion]
        with mock.patch.object(deploy, "_read_deployment_audit_events", return_value=mismatched_audit):
            with self.assertRaisesRegex(deploy.DeploymentError, "unique matching recovery denial"):
                deploy._post_migration_activation_evidence(
                    self.app, active, previous, plan, hashes, request_value,
                )

        partial_binding = {**bound_readiness_failure}
        partial_binding.pop("release_binding_fingerprint")
        with mock.patch.object(
            deploy, "_read_deployment_audit_events", return_value=[*events, partial_binding],
        ):
            with self.assertRaisesRegex(deploy.DeploymentError, "different release"):
                deploy._post_migration_activation_evidence(
                    self.app, active, previous, plan, hashes, request_value,
                )

    def test_forward_activation_takes_a_fresh_backup_and_never_restarts_the_old_backend(self):
        self.app["single_backend_maintenance"] = True
        active, previous, request_value, _, plan, hashes, events = self._post_migration_activation_case()
        self.request = request_value
        initial_state = {"active": active, "previous": previous, "updated_at": "before"}
        self.state.write_text(json.dumps(initial_state), encoding="utf-8")
        self.route.write_text(deploy._stack_route_content(self.app["components"], active["slot"]), encoding="utf-8")
        status = {
            "migration_pending": False,
            "schema_version": "154",
            "migration_target_version": "154",
            "migration_plan": deploy._migration_plan_data(plan),
            "migration_artifact_sha256": hashes,
        }
        with mock.patch.object(deploy, "_read_deployment_audit_events", return_value=events):
            proof = deploy._post_migration_activation_evidence(
                self.app, active, previous, plan, hashes, request_value,
            )
        statuses = iter((status, status, status, status))
        validation_calls = []

        def validate(*args, **kwargs):
            validation_calls.append(kwargs)
            return next(statuses)
        commands = []
        audit_events = []

        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        def switch(_app, slot):
            self.route.write_text(f"switched {slot}\n", encoding="utf-8")

        backup = mock.patch.object(deploy, "_create_verified_production_backup", return_value="20261128-091500F")
        stop_backend = mock.patch.object(deploy, "_stop_stack_backend")
        restart_backend = mock.patch.object(deploy, "_restart_stack_backend")
        patchers = [
            mock.patch.object(deploy, "_validate_database", side_effect=validate),
            mock.patch.object(deploy, "_post_migration_activation_evidence", return_value=proof),
            backup,
            mock.patch.object(deploy, "_assert_no_application_writers"),
            mock.patch.object(deploy, "_secure_env_file", return_value=Path("D:/safe/database.env")),
            mock.patch.object(deploy, "_env_file_values", return_value={"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "romanlms_app", "DB_PASSWORD": "secret"}),
            mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})),
            mock.patch.object(deploy, "run_command", side_effect=run),
            mock.patch.object(deploy, "_verify_image"),
            mock.patch.object(deploy, "_remove_inactive_slot"),
            mock.patch.object(deploy, "_stack_release_healthy"),
            mock.patch.object(deploy, "_verify_retained_stack_images"),
            mock.patch.object(deploy, "_verify_retained_migration_image"),
            mock.patch.object(deploy, "_verify_post_migration_retained_state"),
            mock.patch.object(deploy, "_stack_validate_network"),
            mock.patch.object(deploy, "verify_release_origin"),
            mock.patch.object(deploy, "_switch_stack_route", side_effect=switch),
            mock.patch.object(deploy, "require_storage_mounts"),
            mock.patch.object(deploy, "_append_audit", side_effect=lambda _app, event: audit_events.append(event)),
            mock.patch.object(deploy, "_write_metrics"),
            mock.patch.object(deploy, "_check_backend_start_memory"),
            stop_backend,
            restart_backend,
        ]
        with contextlib.ExitStack() as stack:
            mocks = [stack.enter_context(patcher) for patcher in patchers]
            result = deploy._deploy_stack(self.request, self.app)

        backup_mock = mocks[2]
        backup_mock.assert_called_once_with(self.app, self.request, plan, allow_no_migration=True)
        self.assertEqual(len(validation_calls), 4)
        self.assertTrue(validation_calls[1].get("include_migration_artifacts"))
        self.assertTrue(validation_calls[2].get("include_migration_artifacts"))
        self.assertFalse(validation_calls[0].get("include_migration_artifacts", False))
        self.assertFalse(validation_calls[3].get("include_migration_artifacts", False))
        stop_backend_mock = mocks[-2]
        restart_backend_mock = mocks[-1]
        stop_backend_mock.assert_not_called()
        restart_backend_mock.assert_not_called()
        self.assertEqual(result["commit_sha"], request_value["commit_sha"])
        self.assertEqual(result["schema_activation_recovery_id"], audit_events[0]["recovery_id"])
        new_state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(new_state["active"]["schema_version"], "154")
        self.assertEqual(new_state["active"]["commit_sha"], request_value["commit_sha"])
        self.assertIsNone(new_state["previous"])
        self.assertTrue(any(args[:2] == ["docker", "run"] for args in commands))
        self.assertTrue(self.route.read_text(encoding="utf-8").startswith("switched "))

    def test_verified_v153_drift_audits_then_keeps_backup_and_migration_gates(self):
        self._configure_v133_migration()
        self.app["single_backend_maintenance"] = True
        active, request_value, evidence, plan, status = self._v153_compatibility_case()
        self.request = request_value
        previous = copy.deepcopy(active)
        previous["slot"] = "blue"
        for name, component in previous["components"].items():
            component["slot"] = "blue"
            component["container"] = deploy._container_name(
                deploy._stack_component_app(self.app, name), "blue", previous["commit_sha"],
            )
        self.state.write_text(json.dumps({"active": active, "previous": previous}), encoding="utf-8")
        post_history = (
            *plan.history[:1],
            ("Success", "Versioned", "SQL", "154", "gds runtime minimum table and sequence grants", "/flyway/sql/V154__gds_runtime_minimum_table_and_sequence_grants.sql", -1067200834),
        )
        post_plan = deploy.ForwardMigrationPlan("154", "154", (), "f" * 64, post_history, "c" * 64)
        post_status = {
            "migration_pending": False,
            "schema_version": "154",
            "migration_target_version": "154",
            "migration_plan": deploy._migration_plan_data(post_plan),
        }
        statuses = iter((status, status, post_status))
        events = []
        audit = mock.Mock()
        audit.side_effect = lambda _app, event: events.append(event)
        previous_container_available = mock.Mock(return_value=False)
        patches = [
            mock.patch.object(deploy, "_validate_database", side_effect=lambda *args, **kwargs: next(statuses)),
            mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})),
            mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "", "")),
            mock.patch.object(deploy, "_verify_image"),
            mock.patch.object(deploy, "_verify_retained_stack_images"),
            mock.patch.object(deploy, "_verify_retained_migration_image"),
            mock.patch.object(deploy, "_release_container_available", previous_container_available),
            mock.patch.object(deploy, "_stack_validate_network"),
            mock.patch.object(deploy, "_stack_route_content"),
            mock.patch.object(deploy, "_remove_inactive_slot"),
            mock.patch.object(deploy, "_stack_release_healthy"),
            mock.patch.object(deploy, "_stack_route_healthy"),
            mock.patch.object(deploy, "verify_release_origin"),
            mock.patch.object(deploy, "_switch_stack_route"),
            mock.patch.object(deploy, "require_storage_mounts"),
            mock.patch.object(deploy, "_append_audit", side_effect=audit),
            mock.patch.object(deploy, "_write_metrics"),
            mock.patch.object(deploy, "_create_verified_production_backup", side_effect=lambda *args: events.append("backup") or "20261127-010203F"),
            mock.patch.object(deploy, "_stop_stack_backend", side_effect=lambda *args: events.append("stop-backend")),
            mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/database.env")),
            mock.patch.object(deploy, "_env_file_values", return_value={"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "roman_app", "DB_PASSWORD": "secret"}),
            mock.patch.object(deploy, "_migration_database_env", return_value=(Path("/safe/migration.env"), {"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "romanlms_migrator", "DB_PASSWORD": "migration-secret"})),
            mock.patch.object(deploy, "_assert_no_application_writers"),
            mock.patch.object(deploy, "_run_approved_migration", side_effect=lambda *args: events.append("migrate")),
            mock.patch.object(deploy, "_check_backend_start_memory"),
            mock.patch.object(deploy, "available_memory_bytes", return_value=4 * 1024**3),
        ]
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            result = deploy._deploy_stack(self.request, self.app)

        self.assertIn("schema_reconciliation_id", result)
        self.assertLess(events.index("backup"), events.index("stop-backend"))
        self.assertLess(events.index("stop-backend"), events.index("migrate"))
        reconciliation = next(event for event in events if isinstance(event, dict) and event.get("operation") == "schema-reconciliation")
        self.assertEqual(reconciliation["outcome"], "verified-compatible")
        self.assertEqual(reconciliation["evidence_id"], evidence["id"])
        previous_container_available.assert_not_called()
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["active"]["schema_version"], "154")
        self.assertIsNone(state["previous"])

    def test_schema_reconciliation_backup_failure_preserves_route_state_and_retained_backend(self):
        self._configure_v133_migration()
        self.app["single_backend_maintenance"] = True
        active, request_value, _, _, status = self._v153_compatibility_case()
        self.request = request_value
        previous = copy.deepcopy(active)
        previous["slot"] = "blue"
        for name, component in previous["components"].items():
            component["slot"] = "blue"
            component["container"] = deploy._container_name(
                deploy._stack_component_app(self.app, name), "blue", previous["commit_sha"],
            )
        original_state = {"active": active, "previous": previous}
        original_state_bytes = (json.dumps(original_state) + "\n").encode()
        self.state.write_bytes(original_state_bytes)
        original_route = self.route.read_bytes()
        with mock.patch.object(deploy, "_validate_database", return_value=status), \
             mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "", "")), \
             mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_verify_retained_stack_images"), \
             mock.patch.object(deploy, "_verify_retained_migration_image"), \
             mock.patch.object(deploy, "_stack_validate_network"), \
             mock.patch.object(deploy, "_stack_route_content"), \
             mock.patch.object(deploy, "_stack_release_healthy"), \
             mock.patch.object(deploy, "_stack_route_healthy"), \
             mock.patch.object(deploy, "_append_audit"), \
             mock.patch.object(deploy, "_create_verified_production_backup", side_effect=deploy.DeploymentError("backup verification failed")) as backup, \
             mock.patch.object(deploy, "_stop_stack_backend") as stop, \
             mock.patch.object(deploy, "_run_approved_migration") as migrate, \
             mock.patch.object(deploy, "_restart_stack_backend") as restart:
            with self.assertRaisesRegex(deploy.DeploymentError, "backup verification failed"):
                deploy._deploy_stack(self.request, self.app)
        backup.assert_called_once()
        stop.assert_not_called()
        migrate.assert_not_called()
        restart.assert_called_once_with(self.app, active)
        self.assertEqual(self.state.read_bytes(), original_state_bytes)
        self.assertEqual(self.route.read_bytes(), original_route)

    def test_schema_reconciliation_migration_failure_keeps_forward_recovery_gates(self):
        self._configure_v133_migration()
        self.app["single_backend_maintenance"] = True
        active, request_value, _, _, status = self._v153_compatibility_case()
        self.request = request_value
        original_state = {"active": active, "previous": None}
        original_state_bytes = (json.dumps(original_state) + "\n").encode()
        self.state.write_bytes(original_state_bytes)
        original_route = self.route.read_bytes()
        validations = iter((status, status))
        with mock.patch.object(deploy, "_validate_database", side_effect=lambda *args, **kwargs: next(validations)), \
             mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "", "")), \
             mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_verify_retained_stack_images"), \
             mock.patch.object(deploy, "_verify_retained_migration_image"), \
             mock.patch.object(deploy, "_stack_validate_network"), \
             mock.patch.object(deploy, "_stack_route_content"), \
             mock.patch.object(deploy, "_stack_release_healthy"), \
             mock.patch.object(deploy, "_stack_route_healthy"), \
             mock.patch.object(deploy, "_append_audit"), \
             mock.patch.object(deploy, "_create_verified_production_backup", return_value="20261127-010203F") as backup, \
             mock.patch.object(deploy, "_stop_stack_backend") as stop, \
             mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/database.env")), \
             mock.patch.object(deploy, "_env_file_values", return_value={"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "roman_app", "DB_PASSWORD": "secret"}), \
             mock.patch.object(deploy, "_migration_database_env", return_value=(Path("/safe/migration.env"), {"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "romanlms_migrator", "DB_PASSWORD": "migration-secret"})), \
             mock.patch.object(deploy, "_assert_no_application_writers"), \
             mock.patch.object(deploy, "_run_approved_migration", side_effect=deploy.DeploymentError("Flyway failed")) as migrate, \
             mock.patch.object(deploy, "_restart_stack_backend") as restart:
            with self.assertRaisesRegex(deploy.DeploymentError, "database migrated forward"):
                deploy._deploy_stack(self.request, self.app)
        backup.assert_called_once()
        stop.assert_called_once_with(self.app, active)
        migrate.assert_called_once()
        restart.assert_not_called()
        self.assertEqual(self.state.read_bytes(), original_state_bytes)
        self.assertEqual(self.route.read_bytes(), original_route)

    def test_unhealthy_retained_release_cannot_use_schema_compatibility_evidence(self):
        self._configure_v133_migration()
        active, request_value, _, _, status = self._v153_compatibility_case()
        self.request = request_value
        self.app["single_backend_maintenance"] = True
        self.app["allow_unhealthy_active_replacement"] = True
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        with mock.patch.object(deploy, "_validate_database", return_value=status), \
             mock.patch.object(deploy, "_stack_release_healthy", side_effect=deploy.DeploymentError("Readiness check failed: retained backend unavailable")), \
             mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "registry_session") as registry, \
             mock.patch.object(deploy, "_create_verified_production_backup") as backup:
            with self.assertRaisesRegex(deploy.DeploymentError, "compatibility reconciliation was denied"):
                deploy._deploy_stack(self.request, self.app)
        registry.assert_not_called()
        backup.assert_not_called()
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8"))["active"], active)

    def test_concurrent_release_state_change_is_preserved_and_stops_before_migration(self):
        self._configure_v133_migration()
        active, request_value, _, _, status = self._v153_compatibility_case()
        self.request = request_value
        self.app["single_backend_maintenance"] = True
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        concurrent_state = {"active": active, "previous": None, "external_change": "preserve"}

        def mutate_state(*args):
            self.state.write_text(json.dumps(concurrent_state), encoding="utf-8")
            return "20261127-010203F"

        with mock.patch.object(deploy, "_validate_database", return_value=status), \
             mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "", "")), \
             mock.patch.object(deploy, "_verify_image"), mock.patch.object(deploy, "_verify_retained_stack_images"), \
             mock.patch.object(deploy, "_verify_retained_migration_image"), mock.patch.object(deploy, "_stack_validate_network"), \
             mock.patch.object(deploy, "_stack_route_content"), mock.patch.object(deploy, "_stack_release_healthy"), \
             mock.patch.object(deploy, "_stack_route_healthy"), mock.patch.object(deploy, "_append_audit"), \
             mock.patch.object(deploy, "_create_verified_production_backup", side_effect=mutate_state) as backup, \
             mock.patch.object(deploy, "_stop_stack_backend") as stop, mock.patch.object(deploy, "_run_approved_migration") as migrate, \
             mock.patch.object(deploy, "_restart_stack_backend") as restart:
            with self.assertRaisesRegex(deploy.DeploymentError, "changed concurrently"):
                deploy._deploy_stack(self.request, self.app)
        backup.assert_called_once()
        stop.assert_not_called()
        migrate.assert_not_called()
        restart.assert_not_called()
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), concurrent_state)

    def test_migration_waits_for_backup_quiescence_and_a_fresh_pending_plan(self):
        self._configure_v133_migration()
        self.app["single_backend_maintenance"] = True
        active = self._active_release_with_backend()
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        events = []
        statuses = iter((
            self._database_status(pending=True),
            self._database_status(pending=True),
            self._database_status(schema_version="133"),
        ))

        def validate(*args, **kwargs):
            events.append("database-preflight" if len(events) == 0 else "database-recheck")
            return next(statuses)

        def run(args, **kwargs):
            if args[:2] == ["docker", "run"]:
                events.append("candidate-start")
            return subprocess.CompletedProcess(args, 0, "", "")

        patches = [
            mock.patch.object(deploy, "_validate_database", side_effect=validate),
            mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})),
            mock.patch.object(deploy, "run_command", side_effect=run),
            mock.patch.object(deploy, "_verify_image"),
            mock.patch.object(deploy, "_remove_inactive_slot"),
            mock.patch.object(deploy, "_stack_release_healthy"),
            mock.patch.object(deploy, "verify_release_origin"),
            mock.patch.object(deploy, "_switch_stack_route"),
            mock.patch.object(deploy, "require_storage_mounts"),
            mock.patch.object(deploy, "_append_audit"),
            mock.patch.object(deploy, "_write_metrics"),
            mock.patch.object(deploy, "_create_verified_production_backup", side_effect=lambda *args: events.append("backup") or "20261119-010203F"),
            mock.patch.object(deploy, "_stop_stack_backend", side_effect=lambda *args: events.append("stop-backend")),
            mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/database.env")),
            mock.patch.object(deploy, "_env_file_values", return_value={"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "roman_app", "DB_PASSWORD": "secret"}),
            mock.patch.object(deploy, "_migration_database_env", return_value=(Path("/safe/migration.env"), {"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "romanlms_migrator", "DB_PASSWORD": "migration-secret"})),
            mock.patch.object(deploy, "_assert_no_application_writers", side_effect=lambda *args: events.append("writers-stopped")),
             mock.patch.object(deploy, "_run_approved_migration", side_effect=lambda *args: events.append("migrate")),
            mock.patch.object(deploy, "_check_backend_start_memory"),
            mock.patch.object(deploy, "available_memory_bytes", return_value=4 * 1024**3),
        ]
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            result = deploy._deploy_stack(self.request, self.app)

        self.assertEqual(result["outcome"], "success")
        self.assertLess(events.index("backup"), events.index("stop-backend"))
        self.assertLess(events.index("stop-backend"), events.index("writers-stopped"))
        self.assertLess(events.index("writers-stopped"), events.index("migrate"))
        self.assertLess(events.index("migrate"), events.index("candidate-start"))
        self.assertEqual(events.count("database-recheck"), 2)

    def test_failed_backup_never_stops_backend_or_starts_migration(self):
        self._configure_v133_migration()
        self.app["single_backend_maintenance"] = True
        active = self._active_release_with_backend()
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        commands = []
        run = lambda args, **kwargs: commands.append(args) or subprocess.CompletedProcess(args, 0, "", "")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status(pending=True)), \
             mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_stack_release_healthy"), mock.patch.object(deploy, "_create_verified_production_backup", side_effect=deploy.DeploymentError("backup failed")), \
             mock.patch.object(deploy, "_stop_stack_backend") as stop, mock.patch.object(deploy, "_run_approved_migration") as migrate, \
             mock.patch.object(deploy, "_restart_stack_backend") as restart, mock.patch.object(deploy, "_write_metrics"):
            with self.assertRaisesRegex(deploy.DeploymentError, "backup failed"):
                deploy._deploy_stack(self.request, self.app)
        stop.assert_not_called()
        migrate.assert_not_called()
        restart.assert_called_once_with(self.app, active)
        self.assertFalse(any(args[:2] == ["docker", "run"] for args in commands))

    def test_migration_rejects_a_retained_release_from_an_unapproved_schema(self):
        self._configure_v133_migration()
        self.app["single_backend_maintenance"] = True
        active = self._active_release_with_backend()
        active["schema_version"] = "131"
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status(pending=True)), \
             mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "", "")), \
             mock.patch.object(deploy, "_verify_image"), mock.patch.object(deploy, "_stack_release_healthy"), \
             mock.patch.object(deploy, "_create_verified_production_backup") as backup, \
             mock.patch.object(deploy, "_stop_stack_backend") as stop, \
             mock.patch.object(deploy, "_restart_stack_backend") as restart, \
             mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_write_metrics"):
            with self.assertRaisesRegex(deploy.DeploymentError, "migration source schema"):
                deploy._deploy_stack(self.request, self.app)
        backup.assert_not_called()
        stop.assert_not_called()
        restart.assert_not_called()

    def test_unknown_migration_outcome_never_restarts_the_retained_backend(self):
        self._configure_v133_migration()
        self.app["single_backend_maintenance"] = True
        active = self._active_release_with_backend()
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        statuses = iter((self._database_status(pending=True), self._database_status(pending=True)))
        commands = []

        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(deploy, "_validate_database", side_effect=lambda *args, **kwargs: next(statuses)), \
             mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_stack_release_healthy"), mock.patch.object(deploy, "_create_verified_production_backup", return_value="20261119-010203F"), \
             mock.patch.object(deploy, "_stop_stack_backend"), mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/database.env")), \
             mock.patch.object(deploy, "_env_file_values", return_value={"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "roman_app", "DB_PASSWORD": "secret"}), \
             mock.patch.object(deploy, "_assert_no_application_writers"), \
             mock.patch.object(deploy, "_run_approved_migration", side_effect=deploy.MigrationOutcomeUnknown("unknown")), \
             mock.patch.object(deploy, "_restart_stack_backend") as restart, mock.patch.object(deploy, "_write_metrics"):
            with self.assertRaisesRegex(deploy.DeploymentError, "remains stopped"):
                deploy._deploy_stack(self.request, self.app)
        restart.assert_not_called()
        self.assertFalse(any(args[:2] == ["docker", "run"] for args in commands))

    def test_candidate_failure_after_forward_migration_keeps_old_backend_stopped(self):
        self._configure_v133_migration()
        self.app["single_backend_maintenance"] = True
        active = self._active_release_with_backend()
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        events = []
        statuses = iter((
            self._database_status(pending=True),
            self._database_status(pending=True),
            self._database_status(schema_version="133"),
            self._database_status(schema_version="133"),
        ))
        readiness = iter((None, deploy.DeploymentError("candidate readiness failed")))

        def validate(*args, **kwargs):
            events.append("schema-checked")
            return next(statuses)

        def run(args, **kwargs):
            if args[:2] == ["docker", "run"]:
                events.append("candidate-start")
            return subprocess.CompletedProcess(args, 0, "", "")

        def healthy(*args):
            outcome = next(readiness)
            if isinstance(outcome, Exception):
                raise outcome

        patches = [
            mock.patch.object(deploy, "_validate_database", side_effect=validate),
            mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})),
            mock.patch.object(deploy, "run_command", side_effect=run),
            mock.patch.object(deploy, "_verify_image"),
            mock.patch.object(deploy, "_remove_inactive_slot"),
            mock.patch.object(deploy, "_stack_release_healthy", side_effect=healthy),
            mock.patch.object(deploy, "verify_release_origin"),
            mock.patch.object(deploy, "require_storage_mounts"),
            mock.patch.object(deploy, "_append_audit"),
            mock.patch.object(deploy, "_write_metrics"),
            mock.patch.object(deploy, "_create_verified_production_backup", return_value="20261119-010203F"),
            mock.patch.object(deploy, "_stop_stack_backend"),
            mock.patch.object(deploy, "_secure_env_file", return_value=Path("/safe/database.env")),
            mock.patch.object(deploy, "_env_file_values", return_value={"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "roman_app", "DB_PASSWORD": "secret"}),
            mock.patch.object(deploy, "_migration_database_env", return_value=(Path("/safe/migration.env"), {"DB_URL": "jdbc:postgresql://127.0.0.1:5432/romanlms_prod", "DB_USERNAME": "romanlms_migrator", "DB_PASSWORD": "migration-secret"})),
            mock.patch.object(deploy, "_assert_no_application_writers"),
            mock.patch.object(deploy, "_run_approved_migration"),
            mock.patch.object(deploy, "_restart_stack_backend", side_effect=lambda *args: events.append("retained-backend-restored")),
            mock.patch.object(deploy, "_check_backend_start_memory"),
            mock.patch.object(deploy, "available_memory_bytes", return_value=4 * 1024**3),
        ]
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            switch = stack.enter_context(mock.patch.object(deploy, "_switch_stack_route"))
            with self.assertRaisesRegex(deploy.DeploymentError, "database migrated forward"):
                deploy._deploy_stack(self.request, self.app)

        self.assertNotIn("retained-backend-restored", events)
        self.assertEqual(events.count("candidate-start"), 2)
        switch.assert_not_called()
        self.assertEqual(self.route.read_text(encoding="utf-8"), "return 503;\n")
        restored_state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(restored_state["active"], active)

    def test_startup_diagnostic_reports_state_and_exception_type_without_log_contents(self):
        sensitive_log = (
            "2026-11-09T18:28:28.123456Z ERROR 1 --- org.springframework.context.ApplicationContextException: "
            "Application run failed\n"
            "APPLICATION FAILED TO START\n"
            "2026-11-09T18:28:28.123457Z stderr F Caused by: java.lang.NumberFormatException: "
            "For input string: private-value\n"
            "2026-11-09T18:28:28.123458Z stderr F     at com.romanlms.romanlms_backend.config.StartupPropertyFactory.parse(StartupPropertyFactory.java:42) ~[classes/:na]\n"
            "Picked up JAVA_TOOL_OPTIONS: -XX:+ExitOnOutOfMemoryError\n"
            "re_0123456789abcdefghijklmnopqrstuvwxyz\n"
            "account=user@example.edu"
        )
        responses = [
            subprocess.CompletedProcess([], 0, "exited|1|12|false", ""),
            subprocess.CompletedProcess([], 0, sensitive_log, ""),
        ]
        with mock.patch.object(deploy, "run_command", side_effect=responses):
            diagnostic = deploy._candidate_startup_diagnostic("roman-platform-test-stack-backend-blue-abcdef123456")
        summary = deploy._format_candidate_startup_diagnostic(diagnostic)
        self.assertEqual(diagnostic["container_state"], {
            "status": "exited", "exit_code": 1, "restart_count": 12, "oom_killed": False,
        })
        self.assertIn("org.springframework.context.ApplicationContextException", summary)
        self.assertIn("java.lang.NumberFormatException", summary)
        self.assertIn(
            "com.romanlms.romanlms_backend.config.StartupPropertyFactory.parse(StartupPropertyFactory.java:42)",
            summary,
        )
        self.assertIn("restarts=12", summary)
        self.assertIn("spring_boot_failure_report=true", summary)
        self.assertNotIn("private-value", summary)
        self.assertNotIn("ExitOnOutOfMemoryError", summary)
        self.assertNotIn("re_0123456789", summary)
        self.assertNotIn("user@example.edu", summary)
        self.assertNotIn("account=", summary)

    def test_readiness_error_names_connection_failure_reason(self):
        with mock.patch.object(deploy.urllib.request, "urlopen", side_effect=urllib.error.URLError(ConnectionRefusedError())), \
             mock.patch.object(deploy.time, "sleep"):
            with self.assertRaisesRegex(deploy.DeploymentError, r"URLError \(ConnectionRefusedError\)"):
                deploy._wait_http("http://127.0.0.1:18100/health", "UP", 1)

    def test_deploy_starts_both_components_before_one_route_switch(self):
        commands = []
        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        def switch(app, slot):
            self.assertEqual(sum(args[:2] == ["docker", "run"] for args in commands), 2)
            self.route.write_text("switched " + slot, encoding="utf-8")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_remove_inactive_slot"), mock.patch.object(deploy, "_stack_release_healthy"), \
             mock.patch.object(deploy, "verify_release_origin"), mock.patch.object(deploy, "_switch_stack_route", side_effect=switch), \
             mock.patch.object(deploy, "require_storage_mounts"), mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_write_metrics"):
            result = deploy._deploy_stack(self.request, self.app)
        self.assertEqual(result["slot"], "blue")
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(set(state["active"]["components"]), {"backend", "frontend"})
        self.assertEqual(self.route.read_text(encoding="utf-8"), "switched blue")
        candidate_commands = [args for args in commands if args[:2] == ["docker", "run"]]
        self.assertTrue(all("--publish" not in args and "--ip" in args for args in candidate_commands))

    def test_app_only_release_rechecks_schema_history_before_switching_traffic(self):
        initial = self._database_status()
        changed = copy.deepcopy(initial)
        changed["migration_plan"]["fingerprint"] = "e" * 64
        statuses = iter((initial, changed))
        commands = []

        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(deploy, "_validate_database", side_effect=lambda *args, **kwargs: next(statuses)), \
             mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_remove_inactive_slot"), mock.patch.object(deploy, "_stack_release_healthy"), \
             mock.patch.object(deploy, "verify_release_origin"), mock.patch.object(deploy, "_switch_stack_route") as switch, \
             mock.patch.object(deploy, "_create_verified_production_backup") as backup, \
             mock.patch.object(deploy, "_stop_stack_backend") as stop_backend, \
             mock.patch.object(deploy, "require_storage_mounts"), mock.patch.object(deploy, "_append_audit"), \
             mock.patch.object(deploy, "_write_metrics"):
            with self.assertRaisesRegex(deploy.DeploymentError, "history changed during the application rollout"):
                deploy._deploy_stack(self.request, self.app)

        switch.assert_not_called()
        backup.assert_not_called()
        stop_backend.assert_not_called()
        self.assertEqual(self.route.read_text(encoding="utf-8"), "return 503;\n")
        self.assertEqual(sum(args[:2] == ["docker", "run"] for args in commands), 2)
        self.assertEqual(sum(args[:3] == ["docker", "rm", "-f"] for args in commands), 2)

    def _active_refresh_release(self):
        commit_sha = "d" * 40
        components = {}
        for name in ("backend", "frontend"):
            component = self.app["components"][name]
            component["image_namespace"] = f"ghcr.io/owner/{name}"
            component_app = deploy._stack_component_app(self.app, name)
            components[name] = {
                "slot": "green",
                "commit_sha": commit_sha,
                "container": deploy._container_name(component_app, "green", commit_sha),
                "image": f"ghcr.io/owner/{name}@sha256:{DIGEST}",
            }
        return {
            "app_id": self.app["app_id"],
            "slot": "green",
            "commit_sha": commit_sha,
            "platform_sha": WORKFLOW_SHA,
            "schema_version": "132",
            "components": components,
        }

    def test_runtime_refresh_reuses_verified_digests_and_retains_the_prior_release(self):
        self.app["runtime_refresh_enabled"] = True
        active = self._active_refresh_release()
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        commands = []
        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        def switch(app, slot):
            self.route.write_text("switched " + slot, encoding="utf-8")
        refresh_request = request(operation="refresh-stack")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), \
             mock.patch.object(deploy, "_stack_release_healthy"), mock.patch.object(deploy, "_stack_route_healthy"), \
             mock.patch.object(deploy, "_verify_retained_stack_images"), mock.patch.object(deploy, "_remove_inactive_slot"), \
             mock.patch.object(deploy, "_container_run_args", return_value=["docker", "run"]), mock.patch.object(deploy, "run_command", side_effect=run), \
             mock.patch.object(deploy, "_switch_stack_route", side_effect=switch), mock.patch.object(deploy, "verify_release_origin"), \
             mock.patch.object(deploy, "require_storage_mounts"), mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_write_metrics"):
            result = deploy._refresh_stack(refresh_request, self.app)
        self.assertEqual(result["operation"], "refresh-stack")
        self.assertEqual(result["slot"], "blue")
        self.assertEqual(result["commit_sha"], active["commit_sha"])
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["active"]["commit_sha"], active["commit_sha"])
        self.assertEqual(state["active"]["platform_sha"], WORKFLOW_SHA)
        self.assertEqual(state["previous"], active)
        self.assertEqual(set(state["active"]["components"]), {"backend", "frontend"})
        self.assertEqual(sum(args[:2] == ["docker", "run"] for args in commands), 2)

    def test_runtime_refresh_failure_removes_candidates_and_restores_the_active_backend(self):
        self.app["runtime_refresh_enabled"] = True
        self.app["single_backend_maintenance"] = True
        active = self._active_refresh_release()
        stale_previous = {"slot": "blue", "commit_sha": "a" * 40, "schema_version": "132"}
        self.state.write_text(json.dumps({"active": active, "previous": stale_previous}), encoding="utf-8")
        commands = []
        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        refresh_request = request(operation="refresh-stack")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), \
             mock.patch.object(deploy, "_stack_release_healthy", side_effect=[None, deploy.DeploymentError("candidate failed")]), \
             mock.patch.object(deploy, "_stack_route_healthy"), mock.patch.object(deploy, "_verify_retained_stack_images"), \
             mock.patch.object(deploy, "_remove_inactive_slot"), mock.patch.object(deploy, "_container_run_args", return_value=["docker", "run"]), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_stop_stack_backend"), \
             mock.patch.object(deploy, "_check_backend_start_memory"), mock.patch.object(deploy, "_restart_stack_backend") as restart, \
              mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "require_storage_mounts"):
            with self.assertRaisesRegex(deploy.DeploymentError, "candidate failed"):
                deploy._refresh_stack(refresh_request, self.app)
        restart.assert_called_once_with(self.app, active)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["active"], active)
        self.assertIsNone(state["previous"])
        self.assertEqual(self.route.read_text(encoding="utf-8"), "return 503;\n")
        self.assertTrue(any(args[:3] == ["docker", "rm", "-f"] for args in commands))

    def test_single_backend_maintenance_stops_old_backend_before_starting_candidate(self):
        self.app["single_backend_maintenance"] = True
        old_sha = "d" * 40
        active_components = {}
        for name in ("backend", "frontend"):
            component = deploy._stack_component_app(self.app, name)
            active_components[name] = {
                "slot": "green", "commit_sha": old_sha,
                "container": deploy._container_name(component, "green", old_sha),
                "image": "retained-image",
            }
        self.state.write_text(json.dumps({"active": {
            "app_id": self.app["app_id"], "slot": "green", "commit_sha": old_sha,
            "schema_version": "132", "components": active_components,
        }, "previous": None}), encoding="utf-8")
        commands = []
        statuses = iter(("true", "false"))

        def run(args, **kwargs):
            commands.append(args)
            if args[:3] == ["docker", "inspect", "--format"]:
                return subprocess.CompletedProcess(args, 0, next(statuses), "")
            return subprocess.CompletedProcess(args, 0, "", "")

        def switch(app, slot):
            self.route.write_text("switched " + slot, encoding="utf-8")

        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_remove_inactive_slot"), mock.patch.object(deploy, "_release_container_available", return_value=True), \
             mock.patch.object(deploy, "_stack_release_healthy"), mock.patch.object(deploy, "verify_release_origin"), \
             mock.patch.object(deploy, "_switch_stack_route", side_effect=switch), mock.patch.object(deploy, "require_storage_mounts"), \
             mock.patch.object(deploy, "available_memory_bytes", return_value=4 * 1024**3), \
             mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_write_metrics"):
            result = deploy._deploy_stack(self.request, self.app)

        self.assertEqual(result["outcome"], "success")
        frontend_start = next(i for i, args in enumerate(commands) if args[:2] == ["docker", "run"] and "frontend" in args[args.index("--name") + 1])
        backend_stop = next(i for i, args in enumerate(commands) if args[:2] == ["docker", "stop"])
        backend_start = next(i for i, args in enumerate(commands) if args[:2] == ["docker", "run"] and "backend" in args[args.index("--name") + 1])
        self.assertLess(frontend_start, backend_stop)
        self.assertLess(backend_stop, backend_start)

    def test_single_backend_maintenance_removes_candidate_before_restoring_retained_backend(self):
        self.app["single_backend_maintenance"] = True
        old_sha = "d" * 40
        active_components = {}
        for name in ("backend", "frontend"):
            component = deploy._stack_component_app(self.app, name)
            active_components[name] = {
                "slot": "green", "commit_sha": old_sha,
                "container": deploy._container_name(component, "green", old_sha),
                "image": "retained-image",
            }
        active = {"app_id": self.app["app_id"], "slot": "green", "commit_sha": old_sha,
                  "schema_version": "132", "components": active_components}
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        commands = []
        states = iter(("true", "false", "false"))

        def run(args, **kwargs):
            commands.append(args)
            if args[:3] == ["docker", "inspect", "--format"]:
                return subprocess.CompletedProcess(args, 0, next(states), "")
            return subprocess.CompletedProcess(args, 0, "", "")

        failure = deploy.DeploymentError("Readiness check failed: candidate did not start.")
        health = [None, failure, None]
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_remove_inactive_slot"), mock.patch.object(deploy, "_release_container_available", return_value=True), \
             mock.patch.object(deploy, "available_memory_bytes", return_value=4 * 1024**3), mock.patch.object(deploy, "_stack_release_healthy", side_effect=health), \
             mock.patch.object(deploy, "_stack_route_healthy"), mock.patch.object(deploy, "verify_release_origin"), \
             mock.patch.object(deploy, "_switch_stack_route") as switch, mock.patch.object(deploy, "require_storage_mounts"), \
             mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_write_metrics"):
            with self.assertRaisesRegex(deploy.DeploymentError, "candidate did not start"):
                deploy._deploy_stack(self.request, self.app)

        switch.assert_not_called()
        latest_remove = max(i for i, args in enumerate(commands) if args[:3] == ["docker", "rm", "-f"])
        restore_backend = next(i for i, args in enumerate(commands) if args[:2] == ["docker", "start"] and active_components["backend"]["container"] in args)
        self.assertLess(latest_remove, restore_backend)

    def test_maintenance_rollback_restores_active_backend_when_capacity_gate_fails(self):
        app = dict(self.app, single_backend_maintenance=True, minimum_available_memory_mb=3072)
        active = {"slot": "green", "commit_sha": "b" * 40, "schema_version": "132"}
        previous = {"slot": "blue", "commit_sha": "a" * 40, "schema_version": "132"}
        self.state.write_text(json.dumps({"active": active, "previous": previous}), encoding="utf-8")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "_stop_stack_backend"), \
             mock.patch.object(deploy, "available_memory_bytes", return_value=1024 * 1024**2), \
             mock.patch.object(deploy, "_start_retained_stack") as start_previous, \
             mock.patch.object(deploy, "_restart_stack_backend") as restore_active, mock.patch.object(deploy, "require_storage_mounts"), \
             mock.patch.object(deploy, "_switch_stack_route") as switch, mock.patch.object(deploy, "_append_audit"), \
             mock.patch.object(deploy, "_write_metrics"):
            with self.assertRaisesRegex(deploy.DeploymentError, "Insufficient available memory"):
                deploy._rollback_stack(self.request, app)
        start_previous.assert_not_called()
        restore_active.assert_called_once_with(app, active)
        switch.assert_not_called()

    def test_maintenance_rollback_stops_active_backend_before_starting_retained_release(self):
        app = dict(self.app, single_backend_maintenance=True)
        active = {"slot": "green", "commit_sha": "b" * 40, "schema_version": "132"}
        previous = {"slot": "blue", "commit_sha": "a" * 40, "schema_version": "132"}
        self.state.write_text(json.dumps({"active": active, "previous": previous}), encoding="utf-8")
        events = []
        def stop_backend(*args):
            events.append("stop-active-backend")
        def start_previous(*args):
            events.append("start-retained-release")
            return []
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "_stop_stack_backend", side_effect=stop_backend), \
             mock.patch.object(deploy, "_start_retained_stack", side_effect=start_previous), mock.patch.object(deploy, "verify_release_origin"), \
             mock.patch.object(deploy, "available_memory_bytes", return_value=4 * 1024**3), mock.patch.object(deploy, "_switch_stack_route"), mock.patch.object(deploy, "require_storage_mounts"), \
             mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_write_metrics"):
            result = deploy._rollback_stack(self.request, app)
        self.assertEqual(result["slot"], "blue")
        self.assertEqual(events, ["stop-active-backend", "start-retained-release"])

    def test_unhealthy_active_release_can_be_replaced_after_candidate_is_healthy(self):
        self.app["allow_unhealthy_active_replacement"] = True
        active = {"slot": "blue", "commit_sha": "b" * 40, "schema_version": "132", "components": {}}
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        commands = []
        audit = []

        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        def switch(app, slot):
            self.assertEqual(sum(args[:2] == ["docker", "run"] for args in commands), 2)
            self.route.write_text("switched " + slot, encoding="utf-8")

        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_remove_inactive_slot"), \
             mock.patch.object(deploy, "_stack_release_healthy", side_effect=[deploy.DeploymentError("Readiness check failed: TimeoutError."), None]), \
             mock.patch.object(deploy, "verify_release_origin"), mock.patch.object(deploy, "_switch_stack_route", side_effect=switch), \
             mock.patch.object(deploy, "require_storage_mounts"), mock.patch.object(deploy, "_append_audit", side_effect=lambda app, event: audit.append(event)), \
             mock.patch.object(deploy, "_write_metrics"):
            result = deploy._deploy_stack(self.request, self.app)

        self.assertEqual(result["slot"], "green")
        self.assertEqual(self.route.read_text(encoding="utf-8"), "switched green")
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["active"]["commit_sha"], SHA)
        self.assertEqual(state["previous"], active)
        self.assertEqual(audit[0]["outcome"], "active-readiness-failed")
        target_plan = deploy._migration_plan_from_data(self._database_status()["migration_plan"])
        self.assertEqual(audit[0]["target_commit_sha"], self.request["commit_sha"])
        self.assertEqual(audit[0]["target_platform_sha"], self.request["platform_sha"])
        self.assertEqual(audit[0]["migration_plan_fingerprint"], target_plan.fingerprint)
        self.assertEqual(audit[0]["release_binding_fingerprint"], target_plan.release_fingerprint)

    def test_unhealthy_active_replacement_does_not_hide_candidate_readiness_failure(self):
        self.app["allow_unhealthy_active_replacement"] = True
        active = {"slot": "blue", "commit_sha": "b" * 40, "schema_version": "132", "components": {}}
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        commands = []

        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_remove_inactive_slot"), \
             mock.patch.object(deploy, "_stack_release_healthy", side_effect=[deploy.DeploymentError("Readiness check failed: TimeoutError."), deploy.DeploymentError("Readiness check failed: HTTP 503 or unexpected response.")]), \
             mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_switch_stack_route") as switch:
            with self.assertRaisesRegex(deploy.DeploymentError, "Readiness check failed: HTTP 503"):
                deploy._deploy_stack(self.request, self.app)

        switch.assert_not_called()
        self.assertEqual(self.route.read_text(encoding="utf-8"), "return 503;\n")
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["active"], active)
        self.assertEqual(sum(args[:3] == ["docker", "rm", "-f"] for args in commands), 2)

    def test_unhealthy_active_replacement_does_not_hide_release_state_errors(self):
        self.app["allow_unhealthy_active_replacement"] = True
        active = {"slot": "blue", "commit_sha": "b" * 40, "components": {}}
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), \
             mock.patch.object(deploy, "_stack_release_healthy", side_effect=deploy.DeploymentError("The retained application release state is invalid.")), \
             mock.patch.object(deploy, "registry_session") as registry, mock.patch.object(deploy, "_switch_stack_route") as switch:
            with self.assertRaisesRegex(deploy.DeploymentError, "state is invalid"):
                deploy._deploy_stack(self.request, self.app)
        registry.assert_not_called()
        switch.assert_not_called()

    def test_unhealthy_active_replacement_requires_explicit_server_policy(self):
        active = {"slot": "blue", "commit_sha": "b" * 40, "components": {}}
        self.state.write_text(json.dumps({"active": active, "previous": None}), encoding="utf-8")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), \
             mock.patch.object(deploy, "_stack_release_healthy", side_effect=deploy.DeploymentError("Readiness check failed: TimeoutError.")), \
             mock.patch.object(deploy, "registry_session") as registry, mock.patch.object(deploy, "_switch_stack_route") as switch:
            with self.assertRaisesRegex(deploy.DeploymentError, "Readiness check failed"):
                deploy._deploy_stack(self.request, self.app)
        registry.assert_not_called()
        switch.assert_not_called()

    def test_second_component_failure_removes_started_candidate_and_keeps_route(self):
        commands = []
        def run(args, **kwargs):
            commands.append(args)
            if args[:2] == ["docker", "run"] and sum(c[:2] == ["docker", "run"] for c in commands) == 2:
                raise deploy.DeploymentError("candidate failed")
            return subprocess.CompletedProcess(args, 0, "", "")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_remove_inactive_slot"), mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_switch_stack_route") as switch:
            with self.assertRaisesRegex(deploy.DeploymentError, "candidate failed"):
                deploy._deploy_stack(self.request, self.app)
        switch.assert_not_called()
        self.assertEqual(self.route.read_text(encoding="utf-8"), "return 503;\n")
        self.assertEqual(sum(args[:3] == ["docker", "rm", "-f"] for args in commands), 2)

    def test_failed_migration_preflight_never_pulls_or_switches(self):
        with mock.patch.object(deploy, "_validate_database", side_effect=deploy.DeploymentError("migration preflight")), \
             mock.patch.object(deploy, "registry_session") as registry, mock.patch.object(deploy, "_switch_stack_route") as switch:
            with self.assertRaisesRegex(deploy.DeploymentError, "migration preflight"):
                deploy._deploy_stack(self.request, self.app)
        registry.assert_not_called()
        switch.assert_not_called()

    def test_failure_test_preserves_active_pair_and_records_expected_rejection(self):
        self.app["stack_test_enabled"] = True
        self.app["components"]["backend"]["slot_ips"]["test"] = "172.30.66.41"
        self.app["components"]["frontend"]["slot_ips"]["test"] = "172.30.66.42"
        self.app["components"]["backend"]["unhealthy_test_environment"] = {"DB_URL": "jdbc:postgresql://invalid.example/test"}
        self.app["components"]["backend"]["unhealthy_test_timeout_seconds"] = 1
        active = {"slot": "blue", "commit_sha": SHA}
        self.state.write_text(json.dumps({"active": active}), encoding="utf-8")
        value = request(operation="test-stack", component="backend", image="image-b")
        def run(args, **kwargs):
            return subprocess.CompletedProcess(args, 1 if args[:2] == ["docker", "inspect"] else 0, "", "")
        with mock.patch.object(deploy, "_stack_release_healthy") as health, mock.patch.object(deploy, "_stack_route_healthy") as route, \
             mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "run_command", side_effect=run) as command, mock.patch.object(deploy, "_wait_http", side_effect=deploy.DeploymentError("unhealthy")), \
             mock.patch.object(deploy, "_append_audit") as audit, mock.patch.object(deploy, "_write_metrics") as metrics:
            result = deploy._test_stack_failure(value, self.app)
        self.assertEqual(result["outcome"], "expected-rejection")
        self.assertEqual(health.call_count, 2)
        self.assertEqual(route.call_count, 2)
        self.assertTrue(any(call.args[0][:3] == ["docker", "rm", "-f"] for call in command.call_args_list))
        self.assertEqual(audit.call_args.args[1]["outcome"], "failure")
        self.assertEqual(metrics.call_args.args[2], "failure")

    def test_unhealthy_component_removes_both_candidates_without_switching(self):
        commands = []
        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "registry_session", return_value=contextlib.nullcontext({})), \
             mock.patch.object(deploy, "run_command", side_effect=run), mock.patch.object(deploy, "_verify_image"), \
             mock.patch.object(deploy, "_remove_inactive_slot"), mock.patch.object(deploy, "_stack_release_healthy", side_effect=deploy.DeploymentError("unhealthy")), \
             mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_switch_stack_route") as switch:
            with self.assertRaisesRegex(deploy.DeploymentError, "unhealthy"):
                deploy._deploy_stack(self.request, self.app)
        switch.assert_not_called()
        self.assertEqual(sum(args[:3] == ["docker", "rm", "-f"] for args in commands), 2)
        self.assertEqual(self.route.read_text(encoding="utf-8"), "return 503;\n")

    def test_removal_refuses_active_slot_even_when_docker_returns_ids(self):
        with mock.patch.object(deploy, "_active_containers") as containers:
            with self.assertRaisesRegex(deploy.DeploymentError, "active release"):
                deploy._remove_inactive_slot(APP, "blue", {"slot": "blue", "container": "a-name"})
        containers.assert_not_called()

    def test_rejects_component_address_collision_and_publication(self):
        self.app["components"]["frontend"]["slot_ips"]["blue"] = "172.30.66.21"
        with self.assertRaisesRegex(deploy.DeploymentError, "address policy"):
            deploy._stack_validate_network(self.app)
        self.app["components"]["frontend"]["slot_ips"]["blue"] = "172.30.66.31"
        self.app["components"]["frontend"]["container_publish"] = True
        with self.assertRaisesRegex(deploy.DeploymentError, "without published ports"):
            deploy._stack_validate_network(self.app)

    def test_control_plane_registered_private_addresses_are_unique(self):
        app = CONFIG["applications"]["romanlms-control-plane"]
        deploy._stack_validate_network(app)
        reserved = set(app["reserved_network_ips"])
        component_addresses = {
            address
            for component in app["components"].values()
            for address in component["slot_ips"].values()
        }
        self.assertFalse(reserved & component_addresses)

    def test_control_plane_registered_public_health_route_targets_actuator_endpoint(self):
        app = CONFIG["applications"]["romanlms-control-plane"]
        backend = app["components"]["backend"]
        self.assertEqual(backend["route_prefix"], "/api/")
        self.assertEqual(backend["health_path"], "/actuator/health")
        self.assertEqual(backend["public_health_path"], "/api/actuator/health")
        self.assertEqual(backend["route_health_url"], "http://127.0.0.1:18094/api/actuator/health")
        rendered = deploy._stack_route_content(app["components"], "blue")
        self.assertIn("location = /api/actuator/health", rendered)
        self.assertIn("proxy_pass http://172.30.74.21:8081/actuator/health;", rendered)
        self.assertNotIn("proxy_pass http://172.30.74.21:8081/api/actuator/health;", rendered)

    def test_stack_component_address_waits_for_docker_ipam_to_settle(self):
        app = {"container_network": "private-stack"}
        component = {"slot_ips": {"blue": "172.30.66.21"}}
        inspect_results = [
            subprocess.CompletedProcess([], 0, json.dumps({"private-stack": {"IPAddress": ""}}), ""),
            subprocess.CompletedProcess([], 0, json.dumps({"private-stack": {"IPAddress": "172.30.66.21"}}), ""),
        ]
        with mock.patch.object(deploy, "run_command", side_effect=inspect_results) as inspect, \
             mock.patch.object(deploy.time, "sleep") as pause:
            address = deploy._stack_component_network_ip(app, component, "candidate", "blue")
        self.assertEqual(address, "172.30.66.21")
        self.assertEqual(inspect.call_count, 2)
        pause.assert_called_once_with(deploy.PRIVATE_NETWORK_POLL_INTERVAL_SECONDS)

    def test_stack_component_address_still_rejects_wrong_ip_and_extra_networks(self):
        app = {"container_network": "private-stack"}
        component = {"slot_ips": {"blue": "172.30.66.21"}}
        cases = (
            ({"private-stack": {"IPAddress": "172.30.66.22"}}, "approved private address"),
            ({"private-stack": {"IPAddress": "172.30.66.21"}, "bridge": {"IPAddress": "172.17.0.2"}}, "unapproved private network"),
        )
        for networks, message in cases:
            with self.subTest(networks=networks), \
                 mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, json.dumps(networks), "")):
                with self.assertRaisesRegex(deploy.DeploymentError, message):
                    deploy._stack_component_network_ip(app, component, "candidate", "blue")

    def test_production_host_network_requires_loopback_per_slot_without_published_ports(self):
        app = dict(self.app, container_network="host", container_network_mode="host", allow_host_network=True,
                   components={
                       "backend": {"route_prefix": "/lms/", "container_port": 8080,
                                   "slot_ports": {"blue": 18100, "green": 18102},
                                   "host_network_bind_environment_variable": "SERVER_ADDRESS",
                                   "host_network_port_environment_variable": "SERVER_PORT",
                                   "container_environment_by_slot": {
                                       "blue": {"SERVER_ADDRESS": "127.0.0.1", "SERVER_PORT": "18100"},
                                       "green": {"SERVER_ADDRESS": "127.0.0.1", "SERVER_PORT": "18102"},
                                   },
                                   "route_health_url": "http://127.0.0.1:18081/lms/actuator/health"},
                       "frontend": {"route_prefix": "/", "container_port": 3000,
                                    "slot_ports": {"blue": 18101, "green": 18103},
                                    "host_network_bind_environment_variable": "FRONTEND_BIND_ADDRESS",
                                    "host_network_port_environment_variable": "FRONTEND_PORT",
                                    "container_environment_by_slot": {
                                        "blue": {"FRONTEND_BIND_ADDRESS": "127.0.0.1", "FRONTEND_PORT": "18101"},
                                        "green": {"FRONTEND_BIND_ADDRESS": "127.0.0.1", "FRONTEND_PORT": "18103"},
                                    },
                                    "route_health_url": "http://127.0.0.1:18081/"},
                   })
        deploy._stack_validate_network(app)
        backend = deploy._stack_component_app(app, "backend")
        with mock.patch.object(deploy, "_secure_env_file", return_value=Path("/private/runtime.env")):
            args = deploy._container_run_args(backend, "registry/app@sha256:" + DIGEST, "roman-test", "green", 8080, SHA)
        self.assertIn("--network", args)
        self.assertEqual(args[args.index("--network") + 1], "host")
        self.assertNotIn("--publish", args)
        self.assertIn("SERVER_ADDRESS=127.0.0.1", args)
        self.assertIn("SERVER_PORT=18102", args)

    def test_production_host_network_rejects_non_loopback_bind_and_port_mismatch(self):
        app = dict(self.app, container_network="host", container_network_mode="host", allow_host_network=True,
                   components={
                       "backend": {"route_prefix": "/lms/", "container_port": 8080, "slot_ports": {"blue": 18100, "green": 18102},
                                   "host_network_bind_environment_variable": "SERVER_ADDRESS",
                                   "host_network_port_environment_variable": "SERVER_PORT",
                                   "container_environment_by_slot": {
                                       "blue": {"SERVER_ADDRESS": "0.0.0.0", "SERVER_PORT": "18100"},
                                       "green": {"SERVER_ADDRESS": "127.0.0.1", "SERVER_PORT": "18103"},
                                   },
                                   "route_health_url": "http://127.0.0.1:18081/lms/actuator/health"},
                   })
        with self.assertRaisesRegex(deploy.DeploymentError, "loopback"):
            deploy._stack_component_app(app, "backend")

    def test_host_network_route_preserves_forwarded_https_and_uses_loopback_ports(self):
        components = {
            "backend": {"route_prefix": "/lms/", "slot_ports": {"blue": 18100},
                        "forwarded_proto_variable": "$http_x_forwarded_proto",
                        "health_path": "/lms/actuator/health",
                        "public_health_path": "/lms/actuator/health", "sse_enabled": True},
            "frontend": {"route_prefix": "/", "slot_ports": {"blue": 18101}},
        }
        rendered = deploy._stack_route_content(components, "blue")
        self.assertIn("proxy_pass http://127.0.0.1:18100;", rendered)
        self.assertIn("location = /lms/actuator/health", rendered)
        self.assertIn("proxy_pass http://127.0.0.1:18100/lms/actuator/health;", rendered)
        self.assertIn("proxy_set_header X-Forwarded-Proto $http_x_forwarded_proto;", rendered)
        self.assertIn("proxy_buffering off;", rendered)
        self.assertIn("proxy_request_buffering off;", rendered)

    def test_rollback_switches_both_components_to_the_retained_release(self):
        active = {"slot": "green", "commit_sha": "b" * 40, "schema_version": "132"}
        previous = {"slot": "blue", "commit_sha": "a" * 40, "schema_version": "132"}
        self.state.write_text(json.dumps({"active": active, "previous": previous}), encoding="utf-8")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "_start_retained_stack", return_value=[]) as health, \
             mock.patch.object(deploy, "verify_release_origin"), mock.patch.object(deploy, "_switch_stack_route") as switch, \
             mock.patch.object(deploy, "require_storage_mounts"), mock.patch.object(deploy, "_append_audit"), mock.patch.object(deploy, "_write_metrics"):
            result = deploy._rollback_stack(self.request, self.app)
        health.assert_called_once_with(self.app, previous)
        switch.assert_called_once_with(self.app, "blue")
        self.assertEqual(result["slot"], "blue")
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["active"], previous)
        self.assertEqual(state["previous"], active)

    def test_rollback_rejects_a_different_schema_version(self):
        self.state.write_text(json.dumps({"active": {"slot": "green"}, "previous": {"slot": "blue", "schema_version": "131"}}), encoding="utf-8")
        with mock.patch.object(deploy, "_validate_database", return_value=self._database_status()), mock.patch.object(deploy, "_switch_stack_route") as switch:
            with self.assertRaisesRegex(deploy.DeploymentError, "schema policy"):
                deploy._rollback_stack(self.request, self.app)
        switch.assert_not_called()

    def test_failed_component_route_health_restores_the_whole_prior_route(self):
        with mock.patch.object(deploy, "run_command", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, \
             mock.patch.object(deploy, "_wait_http", side_effect=[None, deploy.DeploymentError("unhealthy")]):
            with self.assertRaisesRegex(deploy.DeploymentError, "unhealthy"):
                deploy._switch_stack_route(self.app, "blue")
        self.assertEqual(self.route.read_text(encoding="utf-8"), "return 503;\n")
        self.assertEqual(sum(call.args[0] == ["systemctl", "reload", "nginx"] for call in run.call_args_list), 2)


class RomanLmsProductionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.app = CONFIG["applications"]["romanlms-production"]

    def test_production_policy_isolated_from_staging_and_uses_only_the_restored_database(self):
        self.assertEqual(self.app["environment"], "production")
        self.assertTrue(self.app["automatic_release_enabled"])
        self.assertEqual(self.app["automatic_workflow_event"], "workflow_run")
        self.assertRegex(self.app["required_ci_workflow_blob_sha"], r"^[0-9a-f]{40}$")
        self.assertTrue(self.app["allow_unhealthy_active_replacement"])
        self.assertEqual(self.app["allowed_platform_shas"], [
            "cc58db3a4ac802249992e60ef498205f5d48e1bb",
            "f14001afa20e54681826394dd06a485dafbdcdac",
            "d5a4b3589c1c5057b94f7355f4f4e5f89a646ea6",
            "03ccb655ad7102decea52b1d3dbd67a53b7933d0",
            "0a6f8563dbb5e8c0d98c7a245c3792d80457f1b7",
            "6dd7bbb99ba15d801ce5de34dcda9fe4670657a1",
            "63b54022e990c0d010cd6ac65902afbb3e1d07d5",
            "eff9b117a741fa17722d85511e24878cb2651707",
            "df2711da492189c5e092338c92548c40011d1926",
            "dbe279fc2f67b3f5dbddd8b7e1eac8fffcd1a3ab",
            "55b1664f281fbc6a3530f54ac073a7ebc6de445c",
            "6b4a259d625b8a27aebbbc864c3c66926900aec8",
            "db3150973746fad8497becd39dfb9bbb3f701556",
            "cf74c8031de7e46fce8fd49f401be973820bfa50",
            "7daa21f7b9ba3f0ee74f58b3e9c74ab2a7ecb87b",
            "fcebbbaa87a2823d66a0b01503f07a6254eeb352",
            "e386312fdccd56670c029a6ff3066e6d03c932dd",
            "5181e684c9daf11b847bbc1ea1feea1cef58aea5",
        ])
        self.assertEqual(
            self.app["required_ci_workflow_blob_sha"],
            "91420a135362aa322f3f516614ead2ece25b560d",
        )
        self.assertEqual(self.app["allowed_database_urls"], ["jdbc:postgresql://127.0.0.1:5432/romanlms_prod"])
        self.assertNotIn("expected_schema_version", self.app)
        self.assertEqual(deploy._schema_migration_policy(self.app), {
            "adapter": "flyway",
            "execution_role": "romanlms_app",
            "max_pending": 32,
            "writer_usernames": ["romanlms_app"],
            "rollback_after_migration": "forward-only",
            "allow_initial_schema": False,
        })
        self.assertEqual(self.app["migration_database_env_file"], "/etc/roman-platform/romanlms-production/migration.env")
        self.assertEqual(self.app["migration_database_username"], "romanlms_migrator")
        self.assertEqual(self.app["production_backup"], {
            "config_file": "/etc/pgbackrest/pgbackrest.conf",
            "stanza": "roman-platform",
            "repository": 1,
            "timeout_seconds": 1200,
        })
        self.assertEqual(
            self.app["flyway_history_exceptions"],
            [
                {"state": state, "category": "Repeatable", "type": "SQL", "version": "", "description": "seed dev data", "filepath": ""}
                for state in ("Deleted", "Missing")
            ],
        )
        self.assertFalse(self.app["container_publish"])

    def test_production_migration_policy_fails_closed_on_unapproved_or_non_forward_changes(self):
        bad_policies = []
        invalid_batch = copy.deepcopy(self.app)
        invalid_batch["schema_migration"]["max_pending"] = 0
        bad_policies.append(invalid_batch)
        unsafe_rollback = copy.deepcopy(self.app)
        unsafe_rollback["schema_migration"]["rollback_after_migration"] = "automatic"
        bad_policies.append(unsafe_rollback)
        unsafe_execution_role = copy.deepcopy(self.app)
        unsafe_execution_role["schema_migration"]["execution_role"] = 'romanlms_app"; DROP TABLE roman_lms.users; --'
        bad_policies.append(unsafe_execution_role)
        unprotected_backup = copy.deepcopy(self.app)
        unprotected_backup["production_backup"]["repository"] = True
        bad_policies.append(unprotected_backup)
        unknown_backup_stanza = copy.deepcopy(self.app)
        unknown_backup_stanza["production_backup"]["stanza"] = "romanlms-prod"
        bad_policies.append(unknown_backup_stanza)
        for policy in bad_policies:
            with self.subTest(policy=policy), self.assertRaises(deploy.DeploymentError):
                deploy._schema_migration_policy(policy)

    def test_production_pool_and_single_backend_policy_are_explicit_and_required(self):
        deploy._validate_romanlms_capacity_policy(self.app)
        self.assertTrue(self.app["single_backend_maintenance"])
        for slot in ("blue", "green"):
            environment = self.app["components"]["backend"]["container_environment_by_slot"][slot]
            self.assertEqual(environment["DB_POOL_MAX_SIZE"], "50")
            self.assertEqual(environment["DB_POOL_MIN_IDLE"], "2")
        bad_app = json.loads(json.dumps(self.app))
        bad_app["components"]["backend"]["container_environment_by_slot"]["green"]["DB_POOL_MAX_SIZE"] = "10"
        with self.assertRaisesRegex(deploy.DeploymentError, "maximum 50"):
            deploy._validate_romanlms_capacity_policy(bad_app)

    def test_production_slo_boundaries_use_boot_compatible_integer_durations(self):
        expected = {
            "MANAGEMENT_METRICS_DISTRIBUTION_SLO_HTTP_SERVER_REQUESTS": "100ms,250ms,500ms,1s,2500ms,5s",
            "MANAGEMENT_METRICS_DISTRIBUTION_SLO_HIKARICP_CONNECTIONS_ACQUIRE": "5ms,10ms,25ms,50ms,100ms,250ms,500ms,1s",
            "MANAGEMENT_METRICS_DISTRIBUTION_SLO_HIKARICP_CONNECTIONS_USAGE": "10ms,100ms,500ms,1s,5s,30s",
            "MANAGEMENT_METRICS_DISTRIBUTION_SLO_HIKARICP_CONNECTIONS_CREATION": "100ms,500ms,1s,2s,5s",
        }
        for slot in ("blue", "green"):
            environment = self.app["components"]["backend"]["container_environment_by_slot"][slot]
            for name, value in expected.items():
                self.assertEqual(environment[name], value)
                for boundary in value.split(","):
                    self.assertRegex(boundary, r"^\d+(?:ns|us|ms|s|m|h|d)?$")

    def test_fcm_uses_only_a_root_owned_read_only_service_account_mount(self):
        component = deploy._stack_component_app(self.app, "backend")
        mount = component["container_secret_file_mounts"][0]
        environment = {
            "ROMANLMS_NOTIFICATIONS_FCM_ENABLED": "true",
            "FIREBASE_PROJECT_ID": "romanlms-prod-project",
            "GOOGLE_APPLICATION_CREDENTIALS": mount["target"],
            "NOTIFICATION_DEVICE_TOKEN_ENCRYPTION_KEY": base64.b64encode(b"k" * 32).decode("ascii"),
        }
        metadata = SimpleNamespace(st_mode=stat.S_IFREG | 0o440, st_uid=0, st_gid=10001)
        service_account = {"type": "service_account", "project_id": "romanlms-prod-project", "client_email": "romanlms@example.invalid", "private_key": "test-only"}
        with mock.patch.object(Path, "lstat", return_value=metadata), mock.patch.object(deploy.os.path, "realpath", return_value=mount["source"]), \
             mock.patch.object(Path, "is_symlink", return_value=False), mock.patch("builtins.open", return_value=io.StringIO(json.dumps(service_account))):
            arguments = deploy._secret_file_mount_args(component, environment)
        self.assertEqual(arguments, ["--mount", "type=bind,src=/etc/roman-platform/romanlms-production/firebase-service-account.json,dst=/run/secrets/firebase-service-account.json,readonly"])

        unsafe_metadata = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0, st_gid=10001)
        with mock.patch.object(Path, "lstat", return_value=unsafe_metadata), mock.patch.object(deploy.os.path, "realpath", return_value=mount["source"]), \
             mock.patch.object(Path, "is_symlink", return_value=False):
            with self.assertRaisesRegex(deploy.DeploymentError, "root-owned read-only"):
                deploy._secret_file_mount_args(component, environment)

    def test_fcm_rejects_a_service_account_for_another_project(self):
        component = deploy._stack_component_app(self.app, "backend")
        mount = component["container_secret_file_mounts"][0]
        environment = {
            "ROMANLMS_NOTIFICATIONS_FCM_ENABLED": "true",
            "FIREBASE_PROJECT_ID": "romanlms-prod-project",
            "GOOGLE_APPLICATION_CREDENTIALS": mount["target"],
            "NOTIFICATION_DEVICE_TOKEN_ENCRYPTION_KEY": base64.b64encode(b"k" * 32).decode("ascii"),
        }
        metadata = SimpleNamespace(st_mode=stat.S_IFREG | 0o440, st_uid=0, st_gid=10001)
        service_account = {"type": "service_account", "project_id": "different-project", "client_email": "romanlms@example.invalid", "private_key": "test-only"}
        with mock.patch.object(Path, "lstat", return_value=metadata), mock.patch.object(deploy.os.path, "realpath", return_value=mount["source"]), \
             mock.patch.object(Path, "is_symlink", return_value=False), mock.patch("builtins.open", return_value=io.StringIO(json.dumps(service_account))):
            with self.assertRaisesRegex(deploy.DeploymentError, "does not match"):
                deploy._secret_file_mount_args(component, environment)

    def test_production_fcm_enablement_requires_explicit_flag_and_credentials(self):
        playbook = yaml.load(
            (ROOT / "deploy" / "ansible" / "install.yml").read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader,
        )
        tasks = playbook[0]["tasks"]
        guard = next(task for task in tasks if task["name"] == "Require production Firebase credentials before enabling FCM")
        self.assertIn("romanlms_firebase_service_account_json is defined", guard["ansible.builtin.assert"]["that"])
        self.assertIn("romanlms_fcm_enabled | default(false) | bool", guard["when"])
        configuration = next(task for task in tasks if task["name"] == "Set production FCM enablement only when explicitly requested")
        self.assertIn("romanlms_fcm_enabled is defined", configuration["when"])
        self.assertIn("^ROMANLMS_NOTIFICATIONS_FCM_ENABLED=", configuration["ansible.builtin.lineinfile"]["regexp"])
        self.assertIn("romanlms_fcm_enabled | bool", configuration["ansible.builtin.lineinfile"]["line"])
        self.assertTrue(configuration["no_log"])
        r2_validation = next(task for task in tasks if task["name"] == "Validate the optional production R2 credentials as a pair")
        self.assertTrue(r2_validation["no_log"])
        self.assertIn("romanlms_s3_access_key_id is defined", r2_validation["ansible.builtin.assert"]["that"])
        self.assertIn("romanlms_s3_secret_access_key is defined", r2_validation["ansible.builtin.assert"]["that"])
        r2_access = next(task for task in tasks if task["name"] == "Install the production R2 S3 access key")
        r2_secret = next(task for task in tasks if task["name"] == "Install the production R2 S3 secret key")
        self.assertTrue(r2_access["no_log"])
        self.assertTrue(r2_secret["no_log"])
        self.assertEqual(r2_access["ansible.builtin.lineinfile"]["regexp"], "^S3_ACCESS_KEY_ID=")
        self.assertEqual(r2_secret["ansible.builtin.lineinfile"]["regexp"], "^S3_SECRET_ACCESS_KEY=")
        integration_tasks = {
            task["name"]
            for task in tasks
            if "romanlms-production-integrations" in task.get("tags", [])
        }
        self.assertEqual(
            integration_tasks,
            {
                "Validate the optional production Firebase service account",
                "Validate the optional production Resend API key",
                "Validate the optional production R2 credentials as a pair",
                "Validate the optional production email sender address",
                "Validate the optional production email sender name",
                "Preserve the production runtime environment before updating secrets",
                "Install the production Firebase service-account credential",
                "Configure the production Firebase project ID",
                "Configure the production Firebase credentials mount path",
                "Require production Firebase credentials before enabling FCM",
                "Set production FCM enablement only when explicitly requested",
                "Install the production Resend API key",
                "Install the production R2 S3 access key",
                "Install the production R2 S3 secret key",
                "Configure the production transactional email sender address",
                "Configure the production transactional email sender name",
                "Enable production transactional email after installing its provider key",
            },
        )
        token_rotation = next(task for task in tasks if task["name"] == "Install the rotated production notification-token encryption key")
        self.assertNotIn("romanlms-production-integrations", token_rotation.get("tags", []))

    def test_verify_skips_candidate_capacity_gate_but_keeps_release_validation(self):
        value = {
            "operation": "verify-stack", "app_id": self.app["app_id"],
            "repository": self.app["repository"], "branch": self.app["production_branch"],
            "commit_sha": SHA, "workflow_sha": SHA,
            "platform_sha": self.app["allowed_platform_shas"][0], "environment": self.app["environment"],
            "release": {"run_id": "12345", "run_attempt": "1", "actor": "RomanYsrael-cmd"},
            "github_token": GITHUB_APP_TOKEN_SAMPLE,
        }
        lock = mock.Mock()
        with mock.patch.object(deploy, "_lock", return_value=lock), mock.patch.object(deploy, "preflight") as preflight, \
             mock.patch.object(deploy, "verify_release_origin"), mock.patch.object(deploy, "_verify_stack_active", return_value={"outcome": "healthy"}):
            result = deploy.execute(value, CONFIG)
        self.assertEqual(result["outcome"], "healthy")
        preflight.assert_called_once_with(self.app, capacity_checks=False, memory_check=False)
        lock.close.assert_called_once_with()
        self.assertEqual(self.app["container_network_mode"], "host")
        deploy._stack_validate_network(self.app)

    def test_production_component_ports_are_loopback_only_and_route_in_one_release_file(self):
        for name, bind_variable, port_variable in (
            ("backend", "SERVER_ADDRESS", "PORT"),
            ("frontend", "FRONTEND_BIND_ADDRESS", "FRONTEND_PORT"),
        ):
            component = deploy._stack_component_app(self.app, name)
            self.assertEqual(component["host_network_bind_environment_variable"], bind_variable)
            self.assertEqual(component["host_network_port_environment_variable"], port_variable)
            self.assertTrue(all(env[bind_variable] == "127.0.0.1" for env in component["container_environment_by_slot"].values()))
            with mock.patch.object(deploy, "_secure_env_file", return_value=Path("/private/runtime.env")), mock.patch.object(deploy, "_env_file_values", return_value={}):
                args = deploy._container_run_args(component, "registry/app@sha256:" + DIGEST, "roman-test", "blue", component["container_port"], SHA)
            self.assertEqual(args[args.index("--network") + 1], "host")
            self.assertNotIn("--publish", args)
        for slot, backend_port, frontend_port in (("blue", 18100, 18101), ("green", 18102, 18103)):
            route = deploy._stack_route_content(self.app["components"], slot)
            self.assertIn(f"proxy_pass http://127.0.0.1:{backend_port};", route)
            self.assertIn(f"proxy_pass http://127.0.0.1:{frontend_port};", route)
            self.assertIn("location = /lms/actuator/health", route)
        gateway = (ROOT / "deploy" / "ansible" / "templates" / "romanlms-production.conf.j2").read_text(encoding="utf-8")
        self.assertIn("listen 127.0.0.1:8081;", gateway)
        self.assertIn("location ^~ /lms/actuator/", gateway)
        self.assertIn("return 404;", gateway)
        control_plane = CONFIG["applications"]["romanlms-control-plane"]
        self.assertIn(f"listen {control_plane['reserved_network_ips'][0]}:18095;", gateway)
        for slot_ip in control_plane["components"]["backend"]["slot_ips"].values():
            self.assertIn(f"allow {slot_ip};", gateway)
        self.assertIn("deny all;", gateway)
        self.assertIn("location ^~ /lms/internal/platform/v1/", gateway)
        self.assertIn("limit_except GET POST PUT", gateway)
        self.assertIn("proxy_pass http://127.0.0.1:8081;", gateway)
        self.assertNotIn("proxy_pass http://127.0.0.1:18100;", gateway)
        self.assertNotIn("proxy_pass http://127.0.0.1:18102;", gateway)


class Phase6PolicyTests(unittest.TestCase):
    def test_private_policy_keeps_network_database_and_publication_closed(self):
        app = CONFIG["applications"]["romanlms-phase6"]
        self.assertFalse(app.get("allow_unhealthy_active_replacement", False))
        deploy._stack_validate_network(app)
        self.assertFalse(app["container_publish"])
        self.assertEqual(app["container_restart_policy"], "no")
        self.assertEqual(
            app["allowed_database_urls"],
            [
                "jdbc:postgresql://romanlms-phase6-db:5432/romanlms_phase6",
                "jdbc:postgresql://romanlms-phase6-db:5432/romanlms_phase6_test",
            ],
        )
        self.assertEqual(app["private_listener_port"], 18081)
        self.assertEqual(set(app["components"]), {"backend", "frontend"})
        self.assertTrue(all(len(value) == 40 for value in app["allowed_platform_shas"]))
        for slot in ("blue", "green"):
            rendered = deploy._stack_route_content(app["components"], slot)
            self.assertIn(app["components"]["backend"]["slot_ips"][slot], rendered)
            self.assertIn(app["components"]["frontend"]["slot_ips"][slot], rendered)


class ForcedCommandLauncherTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("sh"), "POSIX shell is required")
    def test_rejects_remote_commands_before_sudo(self):
        source = (ROOT / "deploy" / "controller" / "bin" / "roman-deploy-ssh").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            marker = temp / "sudo-called"
            fake_sudo = temp / "sudo"
            fake_sudo.write_text(f'#!/bin/sh\nprintf called > "{marker}"\nexit 99\n', encoding="utf-8")
            fake_sudo.chmod(0o755)
            launcher = temp / "launcher"
            launcher.write_text(source.replace("/usr/bin/sudo", str(fake_sudo)), encoding="utf-8")
            launcher.chmod(0o755)

            result = subprocess.run(
                ["sh", str(launcher)],
                env={**os.environ, "SSH_ORIGINAL_COMMAND": "id"},
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )

            self.assertEqual(result.returncode, 2)
            self.assertIn("Remote commands are not accepted", result.stderr)
            self.assertFalse(marker.exists(), "remote commands must be rejected before sudo")


class SmokeFixtureTests(unittest.TestCase):
    def test_unhealthy_mode_returns_503_and_explicit_status(self):
        with mock.patch.dict(os.environ, {"SMOKE_HEALTH_MODE": "unhealthy"}):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), smoke_server.Handler)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_port}/health", timeout=2)
                self.assertEqual(raised.exception.code, 503)
                try:
                    body = json.loads(raised.exception.read().decode("utf-8"))
                finally:
                    raised.exception.close()
                self.assertEqual(body["status"], "unhealthy")
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=2)


class ReadinessCheckTests(unittest.TestCase):
    def test_http_error_reports_the_candidate_status_code(self):
        error = urllib.error.HTTPError(
            "http://127.0.0.1:19082/health",
            503,
            "Service Unavailable",
            {},
            None,
        )
        with mock.patch.object(deploy.urllib.request, "urlopen", side_effect=error):
            with mock.patch.object(deploy.time, "monotonic", side_effect=[0, 0, 2]):
                with mock.patch.object(deploy.time, "sleep"):
                    with self.assertRaisesRegex(
                        deploy.DeploymentError,
                        "Readiness check failed: HTTP 503 or unexpected response",
                    ):
                        deploy._wait_http(
                            "http://127.0.0.1:19082/health",
                            '"status":"ok"',
                            1,
                        )


class WorkflowOriginTests(unittest.TestCase):
    def setUp(self):
        self.app = dict(APP, allowed_platform_shas=[WORKFLOW_SHA])
        self.provenance = mock.patch.object(deploy, "verify_release_provenance", return_value={})
        self.provenance.start()
        self.addCleanup(self.provenance.stop)

    def _responses(self):
        return [
            {
                "event": "workflow_dispatch",
                "status": "in_progress",
                "head_branch": "main",
                "head_sha": WORKFLOW_SHA,
                "run_attempt": 1,
                "actor": {"login": "RomanYsrael-cmd"},
                "path": APP["workflow_path"],
                "referenced_workflows": [{
                    "path": APP["reusable_workflow_path"] + "@" + WORKFLOW_SHA,
                    "sha": WORKFLOW_SHA,
                }],
            },
            {"commit": {"sha": WORKFLOW_SHA}},
            {"commit": {"sha": SHA}},
            {"sha": SHA},
            {"workflow_runs": [{
                "id": 10, "run_attempt": 1, "head_sha": SHA, "head_branch": "main",
                "event": "push", "status": "completed", "conclusion": "success",
                "actor": {"login": "RomanYsrael-cmd"},
            }]},
        ]

    def test_accepts_only_configured_in_progress_main_workflow(self):
        value = request()
        with mock.patch.object(deploy, "github_json", side_effect=self._responses()):
            deploy.verify_release_origin(value, self.app)

    def test_validates_signed_provenance_before_remote_run_and_ci_lookups(self):
        value = request()
        calls = []
        responses = self._responses()

        def verify_provenance(*_args):
            calls.append("provenance")
            return {}

        def github_json(_repository, path, _token):
            calls.append(path)
            return responses.pop(0)

        def verify_ci(*_args):
            calls.append("required-ci")

        with mock.patch.object(deploy, "verify_release_provenance", side_effect=verify_provenance), \
             mock.patch.object(deploy, "github_json", side_effect=github_json), \
             mock.patch.object(deploy, "verify_required_ci", side_effect=verify_ci):
            deploy.verify_release_origin(value, self.app)

        self.assertEqual(calls[0], "provenance")
        self.assertEqual(calls[1:], [
            "actions/runs/12345",
            "branches/main",
            "branches/main",
            f"commits/{SHA}",
            "required-ci",
        ])

    def test_rejects_invalid_provenance_before_contacting_github(self):
        value = request()
        with mock.patch.object(deploy, "verify_release_provenance", side_effect=deploy.ProvenanceError("expired")), \
             mock.patch.object(deploy, "github_json") as github_json:
            with self.assertRaisesRegex(deploy.DeploymentError, "Image provenance verification failed: expired"):
                deploy.verify_release_origin(value, self.app)
        github_json.assert_not_called()

    def test_late_origin_recheck_reuses_the_exact_already_verified_oidc_binding(self):
        value = request()
        with mock.patch.object(deploy, "verify_release_provenance") as provenance, \
             mock.patch.object(deploy, "github_json", side_effect=self._responses()[:4] * 2), \
             mock.patch.object(deploy, "verify_required_ci") as required_ci:
            deploy.verify_release_origin(value, self.app)
            deploy.verify_release_origin(value, self.app)

        provenance.assert_called_once()
        self.assertEqual(required_ci.call_count, 2)

    def test_late_origin_recheck_rejects_a_changed_immutable_provenance_request(self):
        value = request()
        with mock.patch.object(deploy, "verify_release_provenance"), \
             mock.patch.object(deploy, "github_json", side_effect=self._responses()[:4]) as github_json, \
             mock.patch.object(deploy, "verify_required_ci"):
            deploy.verify_release_origin(value, self.app)
            value["commit_sha"] = "f" * 40
            with self.assertRaisesRegex(deploy.DeploymentError, "request changed"):
                deploy.verify_release_origin(value, self.app)
        self.assertEqual(github_json.call_count, 4)

    def test_accepts_only_an_explicit_automatic_workflow_run_with_source_ci_identity(self):
        value = request(
            operation="deploy-stack",
            images={"backend": f"ghcr.io/example/backend@sha256:{DIGEST}", "frontend": f"ghcr.io/example/frontend@sha256:{DIGEST}"},
            migration_image=f"ghcr.io/example/migrator@sha256:{DIGEST}",
            release={
                "run_id": "12345",
                "run_attempt": "1",
                "actor": "RomanYsrael-cmd",
                "mode": "automatic",
                "trigger_run_id": "67890",
                "trigger_run_attempt": "2",
            },
        )
        app = dict(
            self.app,
            automatic_workflow_event="workflow_run",
            automatic_release_enabled=True,
            automatic_operations=["deploy-stack"],
        )
        responses = self._responses()
        responses[0]["event"] = "workflow_run"
        with mock.patch.object(deploy, "github_json", side_effect=responses), \
             mock.patch.object(deploy, "verify_required_ci") as verify_ci:
            deploy.verify_release_origin(value, app)
        verify_ci.assert_called_once_with(value, app)

    def test_rejects_automatic_workflow_run_when_server_release_switch_is_off(self):
        value = request(
            operation="deploy-stack",
            release={
                "run_id": "12345",
                "run_attempt": "1",
                "actor": "RomanYsrael-cmd",
                "mode": "automatic",
                "trigger_run_id": "67890",
                "trigger_run_attempt": "2",
            },
        )
        responses = self._responses()
        responses[0]["event"] = "workflow_run"
        with mock.patch.object(deploy, "github_json", side_effect=responses):
            with self.assertRaisesRegex(deploy.DeploymentError, "not enabled by the server policy"):
                deploy.verify_release_origin(value, dict(self.app, automatic_workflow_event="workflow_run", automatic_release_enabled=False))

    def test_runtime_refresh_requires_exact_commit_ci(self):
        value = request(operation="refresh-stack")
        app = dict(self.app, required_ci_workflow_file="ci.yml")
        with mock.patch.object(deploy, "github_json", side_effect=self._responses()), \
             mock.patch.object(deploy, "verify_required_ci") as required_ci:
            deploy.verify_release_origin(value, app)
        required_ci.assert_called_once_with(value, app)

    def test_rejects_pull_request_workflow(self):
        value = request()
        responses = self._responses()
        responses[0]["event"] = "pull_request"
        with mock.patch.object(deploy, "github_json", side_effect=responses):
            with self.assertRaisesRegex(deploy.DeploymentError, "authorized in-progress"):
                deploy.verify_release_origin(value, self.app)

    def test_rejects_a_different_workflow_file(self):
        value = request()
        responses = self._responses()
        responses[0]["path"] = ".github/workflows/other.yml"
        with mock.patch.object(deploy, "github_json", side_effect=responses):
            with self.assertRaisesRegex(deploy.DeploymentError, "authorized in-progress"):
                deploy.verify_release_origin(value, self.app)

    def test_rejects_non_allowlisted_workflow_actor(self):
        value = request()
        responses = self._responses()
        responses[0]["actor"]["login"] = "unapproved-writer"
        value["release"]["actor"] = "unapproved-writer"
        with mock.patch.object(deploy, "github_json", side_effect=responses):
            with self.assertRaisesRegex(deploy.DeploymentError, "authorized in-progress"):
                deploy.verify_release_origin(value, self.app)


class ImageProvenanceTests(unittest.TestCase):
    def test_checks_image_source_release_and_platform_pin(self):
        labels = {
            "org.opencontainers.image.revision": SHA,
            "org.opencontainers.image.source": "https://github.com/RomanYsrael-cmd/roman-lms",
            "io.roman.platform.source-repository": "https://github.com/RomanYsrael-cmd/roman-infrastructure",
            "io.roman.platform.source-revision": WORKFLOW_SHA,
            "io.roman.deployment.package-repository": "https://github.com/RomanYsrael-cmd/roman-lms",
            "io.roman.deployment.caller-revision": SHA,
        }
        result = SimpleNamespace(stdout=json.dumps(labels), returncode=0, stderr="")
        with mock.patch.object(deploy, "run_command", return_value=result):
            deploy.verify_image_labels(
                "approved-image@sha256:" + DIGEST, SHA, SHA, WORKFLOW_SHA,
                APP["image_package_repository"], APP["image_source_repository"], {},
            )

    def test_rejects_wrong_image_revision(self):
        labels = {
            "org.opencontainers.image.revision": "d" * 40,
            "org.opencontainers.image.source": "https://github.com/RomanYsrael-cmd/roman-lms",
            "io.roman.platform.source-repository": "https://github.com/RomanYsrael-cmd/roman-infrastructure",
            "io.roman.platform.source-revision": WORKFLOW_SHA,
            "io.roman.deployment.package-repository": "https://github.com/RomanYsrael-cmd/roman-lms",
            "io.roman.deployment.caller-revision": SHA,
        }
        result = SimpleNamespace(stdout=json.dumps(labels), returncode=0, stderr="")
        with mock.patch.object(deploy, "run_command", return_value=result):
            with self.assertRaisesRegex(deploy.DeploymentError, "revision label"):
                deploy.verify_image_labels(
                    "approved-image@sha256:" + DIGEST, SHA, SHA, WORKFLOW_SHA,
                    APP["image_package_repository"], APP["image_source_repository"], {},
                )

    def test_runtime_refresh_revalidates_each_retained_immutable_image_and_container(self):
        app = CONFIG["applications"]["romanlms-production"]
        commit_sha = "d" * 40
        release = {"slot": "green", "commit_sha": commit_sha, "platform_sha": "f14001afa20e54681826394dd06a485dafbdcdac", "components": {}}
        responses = []
        expected_images = {}
        for name, component in app["components"].items():
            image = f"{component['image_namespace']}@sha256:{DIGEST}"
            expected_images[name] = image
            release["components"][name] = {"slot": "green", "commit_sha": commit_sha, "container": f"retained-{name}", "image": image}
            responses.extend((
                subprocess.CompletedProcess([], 0, json.dumps([image]), ""),
                subprocess.CompletedProcess([], 0, image, ""),
            ))
        with mock.patch.object(deploy, "run_command", side_effect=responses), mock.patch.object(deploy, "verify_image_labels") as verify:
            deploy._verify_retained_stack_images(app, release)
        self.assertEqual(verify.call_count, 2)
        self.assertEqual({call.args[0] for call in verify.call_args_list}, set(expected_images.values()))
        for call in verify.call_args_list:
            self.assertEqual(call.args[1:4], (commit_sha, commit_sha, release["platform_sha"]))

    def test_runtime_refresh_rejects_mutable_retained_image_reference(self):
        app = CONFIG["applications"]["romanlms-production"]
        commit_sha = "d" * 40
        release = {"slot": "green", "commit_sha": commit_sha, "platform_sha": "f14001afa20e54681826394dd06a485dafbdcdac", "components": {}}
        for name in app["components"]:
            release["components"][name] = {"slot": "green", "commit_sha": commit_sha, "container": f"retained-{name}", "image": "mutable:latest"}
        with mock.patch.object(deploy, "run_command") as run:
            with self.assertRaisesRegex(deploy.DeploymentError, "image identity is invalid"):
                deploy._verify_retained_stack_images(app, release)
        run.assert_not_called()


class GateTests(unittest.TestCase):
    def _healthy_preflight(self):
        return (
            mock.patch.object(deploy.os.path, "ismount", return_value=True),
            mock.patch.object(deploy, "docker_root", return_value="/srv/apps/docker"),
            mock.patch.object(deploy.os.path, "isdir", return_value=True),
            mock.patch.object(deploy.shutil, "disk_usage", return_value=SimpleNamespace(free=12 * 1024**3)),
            mock.patch.object(deploy.os, "cpu_count", return_value=6),
            mock.patch.object(deploy, "available_memory_bytes", return_value=2 * 1024**3),
            mock.patch.object(deploy, "service_is_active", return_value=True),
        )

    def test_mount_gate_fails_closed(self):
        patches = self._healthy_preflight()
        with patches[0] as mount, patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            mount.return_value = False
            with self.assertRaisesRegex(deploy.DeploymentError, "Required storage mount"):
                deploy.preflight(APP)

    def test_disk_gate_rejects_low_space(self):
        patches = self._healthy_preflight()
        with patches[0], patches[1], patches[2], patches[3] as disk, patches[4], patches[5], patches[6]:
            disk.return_value = SimpleNamespace(free=1024)
            with self.assertRaisesRegex(deploy.DeploymentError, "Insufficient free space"):
                deploy.preflight(APP)

    def test_memory_gate_rejects_low_capacity(self):
        patches = self._healthy_preflight()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5] as memory, patches[6]:
            memory.return_value = 128 * 1024**2
            with self.assertRaisesRegex(deploy.DeploymentError, "Insufficient available memory"):
                deploy.preflight(APP)

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0, "requires Linux root-owned test files")
    def test_restore_marker_must_match_approved_backup_and_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "restore.json"
            marker.write_text(json.dumps({"source_sha256": "a" * 64, "schema_version": "132"}), encoding="utf-8")
            marker.chmod(0o600)
            app = dict(APP, backup_marker=str(marker), backup_max_age_hours=24,
                       backup_marker_expected_source_sha256="a" * 64, restore_expected_schema_version="132")
            patches = self._healthy_preflight()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
                deploy.preflight(app)
                marker.write_text(json.dumps({"source_sha256": "b" * 64, "schema_version": "132"}), encoding="utf-8")
                with self.assertRaisesRegex(deploy.DeploymentError, "does not match"):
                    deploy.preflight(app)

    def test_docker_root_must_be_on_apps_drive(self):
        patches = self._healthy_preflight()
        with patches[0], mock.patch.object(deploy, "docker_root", return_value="/var/lib/docker"), patches[2], patches[3], patches[4], patches[5], patches[6]:
            with self.assertRaisesRegex(deploy.DeploymentError, "outside the approved applications SSD"):
                deploy.preflight(APP)

    def test_missing_mount_does_not_write_release_artifacts_to_os_drive(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit_path = Path(tmp) / "deployments.jsonl"
            metrics_path = Path(tmp) / "roman-platform.prom"
            app = dict(APP, history_file=str(audit_path), metrics_file=str(metrics_path))
            with mock.patch.object(deploy.os.path, "ismount", return_value=False):
                with self.assertRaisesRegex(deploy.DeploymentError, "Required storage mount"):
                    deploy._append_audit(app, {"operation": "deploy"})
                with self.assertRaisesRegex(deploy.DeploymentError, "Required storage mount"):
                    deploy._write_metrics(app, {}, "failure", "deploy", 1, "12345", SHA)
            self.assertFalse(audit_path.exists())
            self.assertFalse(metrics_path.exists())

    @unittest.skipIf(deploy.fcntl is None, "Linux file locks are required")
    def test_conflicting_deployment_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = dict(APP, lock_dir=tmp)
            first = deploy._lock(app)
            try:
                with self.assertRaisesRegex(deploy.DeploymentError, "already running"):
                    deploy._lock(app)
            finally:
                first.close()


class AuditLogRedactionTests(unittest.TestCase):
    def test_audit_history_omits_release_credentials_recursively(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit_path = Path(tmp) / "deployments.jsonl"
            app = dict(APP, history_file=str(audit_path))
            sentinels = [
                "github-token-sentinel",
                "registry-token-sentinel",
                "provenance-token-sentinel",
                "nested-id-token-sentinel",
                "nested-api-key-sentinel",
                "nested-private-key-sentinel",
            ]
            event = {
                "operation": "deploy",
                "github_token": sentinels[0],
                "registry_token": sentinels[1],
                "provenance_token": sentinels[2],
                "details": [
                    {"id_token": sentinels[3]},
                    {"api-key": sentinels[4]},
                    {"private_key": sentinels[5]},
                    {"phase": "verified"},
                ],
            }
            with mock.patch.object(deploy, "require_storage_mounts"):
                deploy._append_audit(app, event)

            saved = json.loads(audit_path.read_text(encoding="utf-8"))
            serialized = json.dumps(saved)
            for secret in sentinels:
                self.assertNotIn(secret, serialized)
            self.assertEqual(saved, {"operation": "deploy", "details": [{}, {}, {}, {"phase": "verified"}]})


class RouteSafetyTests(unittest.TestCase):
    def test_failed_nginx_validation_restores_previous_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "active.conf"
            original = "return 503;\n"
            route.write_text(original, encoding="utf-8")
            app = dict(APP, route_file=str(route))
            success = SimpleNamespace(returncode=0, stdout="", stderr="")
            calls = [deploy.DeploymentError("nginx rejected candidate"), success, success]
            with mock.patch.object(deploy, "run_command", side_effect=calls):
                with self.assertRaisesRegex(deploy.DeploymentError, "nginx rejected candidate"):
                    deploy.switch_route(app, 19081)
            self.assertEqual(route.read_text(encoding="utf-8"), original)


class MetricsTests(unittest.TestCase):
    def test_writes_latest_outcome_duration_and_active_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            metrics_path = Path(tmp) / "roman-platform.prom"
            app = dict(APP, metrics_file=str(metrics_path))
            state = {
                "active": {
                    "commit_sha": SHA,
                    "platform_sha": WORKFLOW_SHA,
                    "slot": "blue",
                }
            }

            with mock.patch.object(deploy.os.path, "ismount", return_value=True):
                deploy._write_metrics(app, state, "failure", "deploy", 2.75, "12345", SHA)

            metrics = metrics_path.read_text(encoding="utf-8")
            self.assertIn('roman_platform_last_deployment_info{app_id="platform-smoke",operation="deploy",outcome="failure",workflow_run_id="12345",request_sha="' + SHA + '"} 1', metrics)
            self.assertIn('roman_platform_last_deployment_duration_seconds{app_id="platform-smoke",operation="deploy",outcome="failure",workflow_run_id="12345",request_sha="' + SHA + '"} 2.750', metrics)
            self.assertIn(f'roman_platform_active_release_info{{app_id="platform-smoke",revision="{SHA}",slot="blue"}} 1', metrics)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(metrics_path.stat().st_mode), 0o644)

    def test_stateful_web_active_release_does_not_require_a_blue_green_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            metrics_path = Path(tmp) / "roman-platform.prom"
            app = dict(APP, metrics_file=str(metrics_path))
            state = {"active": {"commit_sha": SHA}}

            with mock.patch.object(deploy.os.path, "ismount", return_value=True):
                deploy._write_metrics(app, state, "success", "deploy-service", 1.0, "12345", SHA)

            metrics = metrics_path.read_text(encoding="utf-8")
            self.assertIn(f'roman_platform_active_release_info{{app_id="platform-smoke",revision="{SHA}"}} 1', metrics)
            self.assertNotIn(",slot=", metrics)

    def test_escapes_prometheus_label_values(self):
        self.assertEqual(deploy._prometheus_label('a"b\\c\nd'), 'a\\"b\\\\c\\nd')


class GrafanaAlertProvisioningTests(unittest.TestCase):
    def test_alert_rule_matches_grafana_normalized_duration_values(self):
        desired = next(
            rule for rule in grafana_alerts.desired_rules("alerts-folder", include_production=True)
            if rule["spec"].get("for") == "2m"
        )
        current = copy.deepcopy(desired)
        current["spec"]["for"] = "2m0s"
        self.assertTrue(grafana_alerts._matches(current, desired))
        current["spec"]["for"] = "3m0s"
        self.assertFalse(grafana_alerts._matches(current, desired))

    def test_private_dashboard_includes_release_health_and_resource_queries(self):
        dashboard = grafana_alerts.desired_dashboard()
        self.assertIn(grafana_alerts.DASHBOARD_TAG, dashboard["tags"])
        queries = " ".join(panel["targets"][0]["expr"] for panel in dashboard["panels"])
        for metric in ("romanlms_phase6_component_up", "romanlms_phase6_http_requests_total", "romanlms_phase6_jvm_memory_used_bytes", "roman_platform_active_release_info", "roman_pgbackrest_last_backup_age_seconds"):
            self.assertIn(metric, queries)

    def test_dashboard_refuses_to_overwrite_an_unmanaged_uid(self):
        with mock.patch.object(grafana_alerts, "api_request", return_value={"dashboard": {"tags": []}}) as api:
            with self.assertRaisesRegex(grafana_alerts.ProvisioningError, "belongs to another dashboard"):
                grafana_alerts._upsert_dashboard("unused", "folder")
        self.assertEqual(api.call_count, 1)
    def test_rules_use_existing_warning_route_and_deployment_metrics(self):
        self.assertEqual(len(grafana_alerts.desired_rules("alerts-folder")), 2)
        rules = grafana_alerts.desired_rules("alerts-folder", include_phase6=True)
        self.assertEqual(len(rules), 6)
        self.assertTrue(all(item["metadata"]["annotations"]["grafana.app/folder"] == "alerts-folder" for item in rules))
        self.assertTrue(all("grafana.app/folder" not in item["metadata"].get("labels", {}) for item in rules))
        self.assertTrue(all("grafana.com/group" not in item["metadata"].get("labels", {}) for item in rules))
        self.assertTrue(all("grafana.com/group-index" not in item["metadata"].get("labels", {}) for item in rules))
        self.assertTrue(all(item["spec"]["labels"]["severity"] == "warning" for item in rules))
        self.assertIn('outcome="failure"', rules[0]["spec"]["expressions"]["A"]["model"]["expr"])
        self.assertIn("bool 120", rules[1]["spec"]["expressions"]["A"]["model"]["expr"])
        self.assertIn('app_id="romanlms-phase6"', rules[2]["spec"]["expressions"]["A"]["model"]["expr"])
        self.assertIn('app_id="romanlms-phase6"', rules[3]["spec"]["expressions"]["A"]["model"]["expr"])
        self.assertTrue(all(item["spec"]["noDataState"] == "Ok" for item in rules))

    def test_production_rules_are_opt_in_and_use_production_only_metrics(self):
        rules = grafana_alerts.desired_rules("alerts-folder", include_production=True)
        self.assertEqual(len(rules), 13)
        production_rules = rules[2:]
        self.assertTrue(all("romanlms-production" in item["metadata"]["name"] for item in production_rules))
        self.assertTrue(all(len(item["metadata"]["name"]) <= 40 for item in rules))
        self.assertTrue(any("romanlms_production_component_up" in item["spec"]["expressions"]["A"]["model"]["expr"] for item in production_rules))
        self.assertTrue(any("romanlms_production_hikaricp_connections_pending" in item["spec"]["expressions"]["A"]["model"]["expr"] for item in production_rules))
        self.assertTrue(any("status=~\"5..\"" in item["spec"]["expressions"]["A"]["model"]["expr"] for item in production_rules))
        self.assertTrue(all(item["spec"]["labels"]["component"] == "romanlms-production" for item in production_rules))

    def test_production_dashboard_covers_pool_latency_http_runtime_and_container_pressure(self):
        dashboard = grafana_alerts.desired_production_dashboard()
        self.assertEqual(dashboard["uid"], "romanlms-production-app")
        self.assertEqual(dashboard["title"], "RomanLMS Production")
        panel_source = "\n".join(panel["targets"][0]["expr"] for panel in dashboard["panels"])
        for metric in (
            "romanlms_production_hikaricp_connections_max",
            "romanlms_production_http_responses_total",
            "romanlms_production_http_requests_by_endpoint_seconds_bucket",
            "romanlms_production_jvm_threads_live",
            "romanlms_production_container_pids_limit_ratio",
            "romanlms_production_container_restart_count",
        ):
            self.assertIn(metric, panel_source)


class ProductionMetricsTests(unittest.TestCase):
    def test_metrics_aggregation_discards_request_labels_and_only_returns_bounded_totals(self):
        aggregated = production_metrics.aggregate_metrics(
            'http_server_requests_seconds_count{status="200",uri="/lms/api/user?email=synthetic"} 3\n'
            'jvm_memory_used_bytes{area="heap"} 1024\n'
            'hikaricp_connections_active{pool="app"} 2\n'
        )
        self.assertEqual(aggregated["http_2xx"], 3)
        self.assertEqual(aggregated["heap_used"], 1024)
        self.assertEqual(aggregated["db_connections"], 2)
        self.assertNotIn("synthetic", repr(aggregated))

    def test_exports_bounded_hikari_http_and_runtime_metrics_without_raw_request_labels(self):
        text = "\n".join([
            'hikaricp_connections_active{pool="db"} 3',
            'hikaricp_connections_idle{pool="db"} 2',
            'hikaricp_connections_pending{pool="db"} 1',
            'hikaricp_connections_max{pool="db"} 50',
            'hikaricp_connections_min{pool="db"} 2',
            'hikaricp_connections_timeout_total{pool="db"} 4',
            'hikaricp_connections_acquire_seconds_count{pool="db"} 10',
            'hikaricp_connections_acquire_seconds_sum{pool="db"} 0.5',
            'hikaricp_connections_acquire_seconds_max{pool="db"} 0.2',
            'hikaricp_connections_acquire_seconds_bucket{pool="db",le="0.1"} 8',
            'hikaricp_connections_acquire_seconds_bucket{pool="db",le="+Inf"} 10',
            'http_server_requests_seconds_count{method="GET",status="200",uri="/lms/api/offerings/123?email=private"} 3',
            'http_server_requests_seconds_count{method="POST",status="500",uri="/lms/api/offerings/123?email=private"} 1',
            'http_server_requests_seconds_sum{method="GET",uri="/lms/api/offerings/123?email=private"} 0.7',
            'http_server_requests_seconds_sum{method="POST",uri="/lms/api/offerings/123?email=private"} 1.2',
            'http_server_requests_seconds_bucket{method="GET",status="200",uri="/lms/api/offerings/123?email=private",le="1"} 3',
            'http_server_requests_seconds_bucket{method="GET",status="200",uri="/lms/api/offerings/123?email=private",le="+Inf"} 3',
            'http_server_requests_seconds_bucket{method="POST",status="500",uri="/lms/api/offerings/123?email=private",le="1"} 0',
            'http_server_requests_seconds_bucket{method="POST",status="500",uri="/lms/api/offerings/123?email=private",le="+Inf"} 1',
            'jvm_threads_live_threads 28',
            'jvm_threads_daemon_threads 18',
            'jvm_threads_peak_threads 32',
            'jvm_gc_pause_seconds_count{action="end of minor GC"} 9',
            'jvm_gc_pause_seconds_sum{action="end of minor GC"} 0.4',
        ])
        aggregated = production_metrics.aggregate_metrics(text)
        self.assertEqual(aggregated["hikari_max"], 50)
        self.assertEqual(aggregated["hikari_min"], 2)
        self.assertEqual(aggregated["hikari_active"], 3)
        self.assertEqual(aggregated["hikari_idle"], 2)
        self.assertEqual(aggregated["hikari_pending"], 1)
        self.assertEqual(aggregated["hikari_timeouts"], 4)
        self.assertEqual(aggregated["hikari_timers"]["acquire"]["count"], 10)
        self.assertEqual(aggregated["http_codes"]["500"], 1)
        self.assertEqual(aggregated["jvm_threads_live"], 28)
        rendered = "\n".join(production_metrics.application_metric_lines(aggregated))
        self.assertIn("romanlms_production_hikaricp_connections_max 50", rendered)
        self.assertIn('endpoint_group="offerings",method="GET"', rendered)
        self.assertIn('status="500"', rendered)
        self.assertNotIn("private", rendered)
        self.assertNotIn("123", rendered)

    def test_docker_stats_reports_process_use_and_limits(self):
        container = "roman-platform-romanlms-production-backend-green-" + SHA[:12]
        stats = json.dumps({"Name": container, "MemUsage": "128MiB / 1024MiB", "CPUPerc": "1.5%", "PIDs": "12"})
        with mock.patch.object(production_metrics.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stats, "")):
            values = production_metrics.docker_stats({"backend": container})
        self.assertEqual(values["backend"]["pids"], 12)
        self.assertEqual(values["backend"]["cpu"], 1.5)
        inspect = subprocess.CompletedProcess([], 0, "1073741824|256|2\n", "")
        with mock.patch.object(production_metrics.subprocess, "run", return_value=inspect):
            limits = production_metrics.docker_resource_limits({"backend": container})
        self.assertEqual(limits["backend"]["memory_limit"], 1073741824)
        self.assertEqual(limits["backend"]["pids_limit"], 256)
        self.assertEqual(limits["backend"]["restart_count"], 2)

    def test_docker_health_requires_the_exact_production_host_network_identity(self):
        for component in ("backend", "frontend"):
            name = f"roman-platform-romanlms-production-{component}-blue-" + SHA[:12]
            result = subprocess.CompletedProcess([], 0, f"host|healthy|romanlms-production-{component}\n", "")
            with mock.patch.object(production_metrics.subprocess, "run", return_value=result):
                self.assertEqual(production_metrics.docker_health(name), 1)

            wrong_label = subprocess.CompletedProcess([], 0, "host|healthy|romanlms-production\n", "")
            with mock.patch.object(production_metrics.subprocess, "run", return_value=wrong_label):
                self.assertEqual(production_metrics.docker_health(name), 0)

            wrong_network = subprocess.CompletedProcess([], 0, f"bridge|healthy|romanlms-production-{component}\n", "")
            with mock.patch.object(production_metrics.subprocess, "run", return_value=wrong_network):
                self.assertEqual(production_metrics.docker_health(name), 0)

    def test_upsert_skips_an_unchanged_rule_when_grafana_omits_zero_for(self):
        desired = grafana_alerts.desired_rules("alerts-folder")[0]
        current_spec = dict(desired["spec"])
        current_spec.pop("for")
        current = {
            "metadata": {"annotations": desired["metadata"]["annotations"]},
            "spec": current_spec,
        }
        with mock.patch.object(grafana_alerts, "api_request", return_value=current) as api:
            self.assertFalse(grafana_alerts._upsert_rule("unused", desired))
        self.assertEqual(api.call_count, 1)

    def test_upsert_refuses_a_rule_uid_owned_by_another_component(self):
        desired = grafana_alerts.desired_rules("alerts-folder")[0]
        current = {"spec": {"labels": {"component": "unrelated"}}}
        with mock.patch.object(grafana_alerts, "api_request", return_value=current):
            with self.assertRaisesRegex(grafana_alerts.ProvisioningError, "belongs to another component"):
                grafana_alerts._upsert_rule("unused", desired)


if __name__ == "__main__":
    unittest.main()
