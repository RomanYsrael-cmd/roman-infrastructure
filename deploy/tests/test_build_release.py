import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "scripts"))

import build_release


class BuildReleaseProfileTests(unittest.TestCase):
    def test_stateful_web_deploy_service_builds_only_registered_main_image(self):
        app = {
            "deployment_profile": "stateful-web",
            "image_namespace": "ghcr.io/romanysrael-cmd/roman-drive",
            "build": {
                "components": {
                    "main": {"context": ".", "dockerfile": "Dockerfile"},
                },
            },
        }

        specs = build_release._specs_for_operation(app, "deploy-service", "")

        self.assertEqual(
            specs,
            [("main", {"context": ".", "dockerfile": "Dockerfile"}, app["image_namespace"], "main")],
        )

    def test_existing_single_image_profiles_keep_their_build_behavior(self):
        for profile in ("static-web", "backend-api", "worker", "scheduled-job", "stateful-service", "game-server"):
            with self.subTest(profile=profile):
                app = {
                    "deployment_profile": profile,
                    "image_namespace": "ghcr.io/example/application",
                    "build": {"components": {"main": {"context": ".", "dockerfile": "Dockerfile"}}},
                }
                specs = build_release._specs_for_operation(app, "deploy-service", "")
                self.assertEqual([item[0] for item in specs], ["main"])

    def test_build_only_profile_cannot_be_used_as_a_single_service(self):
        app = {
            "deployment_profile": "build-only",
            "image_namespace": "ghcr.io/example/application",
            "build": {"components": {"main": {"context": ".", "dockerfile": "Dockerfile"}}},
        }
        with self.assertRaisesRegex(build_release.BuildError, "single-image release"):
            build_release._specs_for_operation(app, "deploy-service", "")


if __name__ == "__main__":
    unittest.main()
