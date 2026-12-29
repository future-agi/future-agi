"""Contract tests for services/omega-gateway/docker-compose.selfhost.yml."""

from __future__ import annotations

import unittest
from pathlib import Path

try:
    import yaml

    HAVE_YAML = True
except ModuleNotFoundError:
    HAVE_YAML = False

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "services" / "omega-gateway" / "docker-compose.selfhost.yml"


class OmegaGatewaySelfhostComposeTests(unittest.TestCase):
    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_redis_with_cap_drop_all_sets_non_root_user_or_setuid_setgid(self) -> None:
        doc = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
        redis_svc = doc["services"]["redis"]
        self.assertIn("redis:7-alpine", str(redis_svc.get("image", "")))
        cap_drop = {str(c).upper() for c in (redis_svc.get("cap_drop") or [])}
        if "ALL" in cap_drop:
            user = str(redis_svc.get("user") or "").strip()
            cap_add = {str(c).upper() for c in (redis_svc.get("cap_add") or [])}
            has_non_root_user = bool(user) and user not in {"root", "0", "0:0"}
            has_su_caps = {"SETUID", "SETGID"}.issubset(cap_add)
            self.assertTrue(
                has_non_root_user or has_su_caps,
                "redis:7-alpine with cap_drop: [ALL] must specify a non-root user "
                "(e.g. user: redis) or cap_add: [SETUID, SETGID] so docker-entrypoint.sh "
                "does not fail under su-exec.",
            )


if __name__ == "__main__":
    unittest.main()
