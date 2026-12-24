"""Unit tests for GATEWAY_POOL_MASTER_KEY policy checks in rendered_checks.py."""

import importlib.util
import unittest
from pathlib import Path

CHART = Path(__file__).resolve().parent.parent


def load_rendered_checks():
    spec = importlib.util.spec_from_file_location(
        "rendered_checks", CHART / "hack/rendered_checks.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def gateway_deployment(*, optional_pool_key: bool, cloud: str = "") -> dict:
    pool_ref = {"name": "futureagi-app", "key": "GATEWAY_POOL_MASTER_KEY"}
    if optional_pool_key:
        pool_ref["optional"] = True
    env = [
        {
            "name": "GATEWAY_POOL_STORE_PATH",
            "value": "/var/lib/agentcc-gateway/account-pools.json",
        },
        {
            "name": "AGENTCC_REDIS_ADDRESS",
            "value": "redis:6379",
        },
        {
            "name": "GATEWAY_POOL_MASTER_KEY",
            "valueFrom": {"secretKeyRef": pool_ref},
        },
        {
            "name": "FI_API_SECRET_PEPPER",
            "valueFrom": {
                "secretKeyRef": {
                    "name": "futureagi-app",
                    "key": "FI_API_SECRET_PEPPER",
                    "optional": True,
                }
            },
        },
        {
            "name": "FI_API_SECRET_PEPPERS_RETIRED",
            "valueFrom": {
                "secretKeyRef": {
                    "name": "futureagi-app",
                    "key": "FI_API_SECRET_PEPPERS_RETIRED",
                    "optional": True,
                }
            },
        },
    ]
    if cloud:
        env.append({"name": "CLOUD_DEPLOYMENT", "value": cloud})
    return {
        "kind": "Deployment",
        "metadata": {
            "name": "futureagi-agentcc-gateway",
            "labels": {"app.kubernetes.io/component": "agentcc-gateway"},
        },
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "agentcc-gateway",
                            "ports": [{"name": "http", "containerPort": 8080}],
                            "env": env,
                        }
                    ]
                }
            }
        },
    }


CLOUD_OPTIONAL = (
    "cloud: GATEWAY_POOL_MASTER_KEY must not be optional with CLOUD_DEPLOYMENT"
)
SELF_HOSTED_OPTIONAL = (
    "non-cloud: GATEWAY_POOL_MASTER_KEY must not be optional with CLOUD_DEPLOYMENT"
)


class GatewayPoolMasterKeyPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checks = load_rendered_checks()

    def test_gitops_requires_optional_gateway_pool_master_key(self):
        # Self-hosted existingSecret installs made before the eighth key keep
        # starting without it, so the gitops render marks it optional.
        self.assertEqual(
            self.checks.check_gitops([gateway_deployment(optional_pool_key=True)]),
            [],
        )
        failures = self.checks.check_gitops(
            [gateway_deployment(optional_pool_key=False)]
        )
        self.assertTrue(
            any(
                "must mark GATEWAY_POOL_MASTER_KEY optional: true" in msg
                for msg in failures
            ),
            failures,
        )

    def test_check_render_allows_optional_key_only_without_cloud(self):
        self_hosted = self.checks.check_render(
            "non-cloud", [gateway_deployment(optional_pool_key=True)]
        )
        self.assertNotIn(SELF_HOSTED_OPTIONAL, self_hosted)

        cloud = self.checks.check_render(
            "cloud", [gateway_deployment(optional_pool_key=True, cloud="US")]
        )
        self.assertIn(CLOUD_OPTIONAL, cloud)

        cloud_required = self.checks.check_render(
            "cloud", [gateway_deployment(optional_pool_key=False, cloud="US")]
        )
        self.assertNotIn(CLOUD_OPTIONAL, cloud_required)

    def test_templates_keep_key_optional_for_self_hosted_existing_secret(self):
        env_tpl = (CHART / "templates/_env.tpl").read_text(encoding="utf-8")
        self.assertIn(
            "{{- $poolKeyOptional := and (not $gwCloud) "
            '(ne (toString $v.secrets.existingSecret) "") '
            '(eq (toString $v.secrets.gatewayPoolMasterKey) "") -}}',
            env_tpl,
        )
        self.assertIn(
            '"key" "GATEWAY_POOL_MASTER_KEY" "optional" $poolKeyOptional)',
            env_tpl,
        )

        validate_tpl = (CHART / "templates/validate.yaml").read_text(encoding="utf-8")
        self.assertIn(
            "{{- if and $gwCloudVal $v.secrets.existingSecret "
            "(not $v.secrets.gatewayPoolMasterKey) "
            "(not (hasKey ($gw.extraEnv | default dict) "
            '"GATEWAY_POOL_MASTER_KEY")) -}}',
            validate_tpl,
        )
        self.assertIn("required when CLOUD_DEPLOYMENT=", validate_tpl)

        notes = (CHART / "templates/NOTES.txt").read_text(encoding="utf-8")
        self.assertIn("Connected Accounts\n         are lost on every restart", notes)


if __name__ == "__main__":
    unittest.main()
