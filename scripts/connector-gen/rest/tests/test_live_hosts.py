"""A live-mode rest provider calls the vendor's live host.

The runtime sends each tool's call to the tool's `x-origin`, and the user's
credential goes with it (README, "URL"). A provider whose manifest tells the
user to enter a live key must therefore not generate a tool whose x-origin is
the vendor's test environment: the live key would go to a host that does not
know it, and the tools would never read live data.

This reads the repository's real catalog (data only, no network)."""

from __future__ import annotations

import json
import re

import support

CATALOG = support.HERE.parents[3] / "agentcc-gateway" / "catalog" / "connectors"
# A host label that names a non-live environment: adyen's "-test.", others'
# "sandbox", "staging", "demo".
NON_LIVE = re.compile(r"(^|[.-])(test|sandbox|staging|stage|demo)([.-]|$)", re.I)


def _origins(path):
    doc = json.loads(path.read_text())
    tools = doc["tools"] if isinstance(doc, dict) and "tools" in doc else doc
    for t in tools:
        schema = t.get("inputSchema", t)
        if isinstance(schema, dict) and "x-origin" in schema:
            yield t.get("name", "?"), schema["x-origin"]


def test_no_generated_tool_targets_a_non_live_host():
    files = sorted(CATALOG.glob("apps/*/providers/*/tools.generated.json"))
    assert files, "the real catalog has no generated tools"
    bad = []
    for f in files:
        for name, origin in _origins(f):
            host = origin.split("://", 1)[-1].split("/", 1)[0]
            if NON_LIVE.search(host):
                bad.append(f"{f.parent.parent.parent.name}/{name}: {origin}")
    assert not bad, "tools target a non-live host:\n" + "\n".join(bad)


def test_adyen_calls_the_live_balance_platform_host():
    f = CATALOG / "apps/adyen/providers/futureagi-rest/tools.generated.json"
    origins = {o for _, o in _origins(f)}
    assert origins == {"https://balanceplatform-api-live.adyen.com"}
