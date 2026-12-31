"""Guard that Helm chart kubeconform validation pins both schema sources."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CHECK_SH = REPO / "deploy" / "helm" / "futureagi" / "hack" / "check.sh"

_KUBE_SCHEMA_RE = re.compile(
    r'^kube_schemas=\$\{KUBE_SCHEMAS:-"https://raw\.githubusercontent\.com/'
    r'yannh/kubernetes-json-schema/([0-9a-f]{40})/\{\{\.NormalizedKubernetesVersion\}\}'
    r'-standalone\{\{\.StrictSuffix\}\}/\{\{\.ResourceKind\}\}'
    r'\{\{\.KindSuffix\}\}\.json"\}$',
    re.MULTILINE,
)
_CRD_SCHEMA_RE = re.compile(
    r'^crd_schemas=\$\{CRD_SCHEMAS:-"https://raw\.githubusercontent\.com/'
    r'datreeio/CRDs-catalog/([0-9a-f]{40})/\{\{\.Group\}\}/'
    r'\{\{\.ResourceKind\}\}_\{\{\.ResourceAPIVersion\}\}\.json"\}$',
    re.MULTILINE,
)


class TestHelmKubeconformSchemaPins(unittest.TestCase):
    def setUp(self) -> None:
        self.text = CHECK_SH.read_text(encoding="utf-8")

    def test_kubernetes_and_crd_schema_sources_are_pinned_to_commit_shas(self) -> None:
        kube_match = _KUBE_SCHEMA_RE.search(self.text)
        crd_match = _CRD_SCHEMA_RE.search(self.text)
        self.assertIsNotNone(
            kube_match,
            "check.sh must pin kube_schemas to a 40-hex commit SHA of "
            "yannh/kubernetes-json-schema",
        )
        self.assertIsNotNone(
            crd_match,
            "check.sh must pin crd_schemas to a 40-hex commit SHA of "
            "datreeio/CRDs-catalog",
        )

    def test_no_floating_default_or_branch_schema_locations(self) -> None:
        self.assertNotIn("-schema-location default", self.text)
        self.assertNotIn("datreeio/CRDs-catalog/main/", self.text)
        self.assertNotIn("yannh/kubernetes-json-schema/master/", self.text)

    def test_every_kubeconform_call_uses_pinned_kube_schemas(self) -> None:
        lines = self.text.splitlines()
        invocations: list[str] = []
        i = 0
        while i < len(lines):
            stripped = lines[i].strip()
            if stripped.startswith("check_schemas -"):
                cmd = stripped
                while cmd.endswith("\\") and i + 1 < len(lines):
                    i += 1
                    cmd = cmd[:-1].rstrip() + " " + lines[i].strip()
                invocations.append(cmd)
            i += 1
        self.assertGreaterEqual(len(invocations), 3)
        for cmd in invocations:
            self.assertIn('-schema-location "$kube_schemas"', cmd)

    def test_kube_versions_matrix_is_unchanged(self) -> None:
        self.assertIn('kube_versions=${KUBE_VERSIONS:-"1.27.0 1.37.0"}', self.text)


if __name__ == "__main__":
    unittest.main()
