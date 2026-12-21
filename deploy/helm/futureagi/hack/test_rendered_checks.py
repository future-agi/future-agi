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


def gateway_deployment(*, optional_pool_key: bool) -> dict:
    pool_ref = {"name": "futureagi-app", "key": "GATEWAY_POOL_MASTER_KEY"}
    if optional_pool_key:
        pool_ref["optional"] = True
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
                            "env": [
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
                            ],
                        }
                    ]
                }
            }
        },
    }


class GatewayPoolMasterKeyPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checks = load_rendered_checks()

    def test_gitops_rejects_optional_gateway_pool_master_key(self):
        self.assertEqual(
            self.checks.check_gitops([gateway_deployment(optional_pool_key=False)]),
            [],
        )
        failures = self.checks.check_gitops([gateway_deployment(optional_pool_key=True)])
        self.assertTrue(
            any("must not mark GATEWAY_POOL_MASTER_KEY optional" in msg for msg in failures),
            failures,
        )

    def test_check_render_rejects_optional_gateway_pool_master_key(self):
        failures = self.checks.check_render(
            "non-cloud", [gateway_deployment(optional_pool_key=True)]
        )
        self.assertIn("non-cloud: GATEWAY_POOL_MASTER_KEY must not be optional", failures)

        clean_failures = self.checks.check_render(
            "non-cloud", [gateway_deployment(optional_pool_key=False)]
        )
        self.assertNotIn(
            "non-cloud: GATEWAY_POOL_MASTER_KEY must not be optional", clean_failures
        )

    def test_templates_require_gateway_pool_master_key_without_cloud_gate(self):
        env_tpl = (CHART / "templates/_env.tpl").read_text(encoding="utf-8")
        self.assertNotIn("poolKeyOptional", env_tpl)
        self.assertIn(
            '(dict "name" "GATEWAY_POOL_MASTER_KEY" "secret" (include "futureagi.gatewayPoolSecretName" $root) "key" "GATEWAY_POOL_MASTER_KEY")',
            env_tpl,
        )

        validate_tpl = (CHART / "templates/validate.yaml").read_text(encoding="utf-8")
        self.assertIn(
            '{{- if and $v.secrets.existingSecret (not $v.secrets.gatewayPoolMasterKey) (not (hasKey ($gw.extraEnv | default dict) "GATEWAY_POOL_MASTER_KEY")) -}}',
            validate_tpl,
        )
        self.assertNotIn("required when CLOUD_DEPLOYMENT=", validate_tpl)



class HelmNotesCodeExecutorTests(unittest.TestCase):
    def test_notes_mentions_builtin_function_evals_when_code_executor_disabled(self):
        notes_tpl = (CHART / "templates/NOTES.txt").read_text(encoding="utf-8")
        marker = "{{- if $v.codeExecutor.enabled }}"
        self.assertIn(marker, notes_tpl)
        disabled_section = (
            notes_tpl.split(marker, 1)[1]
            .split("{{- else }}", 1)[1]
            .split("{{- end }}", 1)[0]
        )
        self.assertIn("Custom code evals", disabled_section)
        self.assertIn("built-in function evals", disabled_section)
        self.assertIn("is_json", disabled_section)
        self.assertIn("codeExecutor.enabled=true", disabled_section)

if __name__ == "__main__":
    unittest.main()
