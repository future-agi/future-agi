"""IR-CN23-3: the connectors runtime sits on a gateway-only network.

Compose: service agentcc-connectors on an internal network shared only with
agentcc-gateway. Helm: the runtime's NetworkPolicy admits only gateway pods.
Static checks; no daemon, cluster or helm binary needed.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.distributed.yml"
HELM_DIR = ROOT / "deploy/helm/futureagi"
CN = HELM_DIR / "templates/agentcc-connectors"
NET = "agentcc-connectors-net"
EGRESS = "agentcc-connectors-egress"
DECISION = "IR-CN23-3: isolated network, plaintext inside it"
CNI_SENTENCE = (
    "The agentcc-connectors NetworkPolicy isolates the runtime only on a cluster "
    "whose CNI enforces NetworkPolicy; without one, do not enable the runtime "
    "(or add mTLS)."
)


def networks_of(service: dict) -> list[str]:
    nets = service.get("networks", ["default"])
    return sorted(nets if isinstance(nets, list) else nets.keys())


class ComposeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        cls.services = cls.doc["services"]

    def svc(self) -> dict:
        self.assertIn("agentcc-connectors", self.services)
        return self.services["agentcc-connectors"]

    def test_a_service_hardening_and_networks(self) -> None:
        s = self.svc()
        self.assertEqual(networks_of(s), sorted([NET, EGRESS]))
        self.assertNotIn("ports", s)
        self.assertIs(s.get("read_only"), True)
        self.assertEqual(s.get("cap_drop"), ["ALL"])
        self.assertIn("no-new-privileges:true", s.get("security_opt", []))
        self.assertEqual(str(s.get("user")), "65532")
        self.assertEqual(s.get("entrypoint"), ["/app/agentcc-connectors"])
        self.assertEqual(s.get("command"), ["--addr", ":8790"])
        test = s["healthcheck"]["test"]
        self.assertIn("http://127.0.0.1:8790/healthz", " ".join(test))
        self.assertNotIn("8080", " ".join(test))

    def test_a_service_is_off_by_default_and_uses_gateway_image(self) -> None:
        s = self.svc()
        self.assertIn("connectors", s.get("profiles", []))
        self.assertEqual(s["image"], self.services["agentcc-gateway"]["image"])
        self.assertNotIn("AGENTCC_ADMIN_TOKEN", s.get("environment", {}))

    def test_b_network_is_internal(self) -> None:
        nets = self.doc.get("networks", {})
        self.assertIs((nets.get(NET) or {}).get("internal"), True)
        self.assertIn(EGRESS, nets)
        self.assertFalse((nets[EGRESS] or {}).get("internal", False))

    def test_c_only_gateway_and_runtime_on_the_network(self) -> None:
        on = sorted(n for n, s in self.services.items() if NET in networks_of(s))
        self.assertEqual(on, ["agentcc-connectors", "agentcc-gateway"])
        on = sorted(n for n, s in self.services.items() if EGRESS in networks_of(s))
        self.assertEqual(on, ["agentcc-connectors"])

    def test_d_gateway_keeps_its_networks(self) -> None:
        # Before this change the gateway sat on the project's default network.
        self.assertIn("default", networks_of(self.services["agentcc-gateway"]))


class HelmTest(unittest.TestCase):
    def test_e_policy_ingress_only_gateway_on_runtime_port(self) -> None:
        text = (CN / "networkpolicy.yaml").read_text(encoding="utf-8")
        ingress = text.split("ingress:")[1].split("egress:")[0]
        self.assertEqual(ingress.count("podSelector"), 1)
        self.assertEqual(ingress.count("namespaceSelector"), 0)
        self.assertEqual(ingress.count("ipBlock"), 0)
        self.assertIn('"component" "agentcc-gateway"', ingress)
        self.assertIn("agentccConnectors.port", ingress)
        egress = text.split("egress:")[1]
        for private in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8"):
            self.assertIn(private, egress.split("except:")[1])
        self.assertNotRegex(egress, r"cidr:\s*(10\.|172\.|192\.168|169\.254)")

    def test_f_decision_recorded(self) -> None:
        text = (CN / "_helpers.tpl").read_text(encoding="utf-8")
        self.assertIn(DECISION, text)
        self.assertNotRegex(text, r"open decision,? IR-CN23-3")
        self.assertNotIn("Enable the runtime only from a release where that", text)

    def test_h_cni_enforcement_sentence(self) -> None:
        # Wrapped prose: compare with whitespace collapsed. The chart has no
        # values.yaml key for the runtime, so the sentence lives in the
        # template's deploy notes and in the chart README.
        for path in (CN / "_helpers.tpl", HELM_DIR / "README.md"):
            text = " ".join(re.sub(r"^\s*(//|#)", "", path.read_text(encoding="utf-8"), flags=re.M).split())
            self.assertIn(CNI_SENTENCE, text, str(path.relative_to(ROOT)))

    def test_g_no_private_allow_for_the_runtime(self) -> None:
        # The hosted profile's control-plane entry (backend) is pre-existing;
        # nothing may admit the connectors runtime.
        for path in HELM_DIR.rglob("*"):
            if not path.is_file() or path.suffix not in {".yaml", ".yml", ".tpl"}:
                continue
            if path.name.startswith("test_"):
                continue
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"PRIVATE_ALLOW|private_allow", line):
                    self.assertNotRegex(
                        line, r"connectors|dialAddress",
                        f"{path.relative_to(ROOT)}:{n}",
                    )
        helpers = (CN / "_helpers.tpl").read_text(encoding="utf-8")
        self.assertNotIn("the chart adds the Service's in-cluster host:port there", helpers)


if __name__ == "__main__":
    unittest.main()
