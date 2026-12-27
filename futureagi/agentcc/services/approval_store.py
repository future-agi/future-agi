"""Whether the gateway has a store for tool approvals, as the gateway says it.

The gateway keeps approvals in Redis alone. One that was started without Redis
refuses every call that needs approval, and nobody can approve anything, so an
approval rule cannot be switched on there. A gateway whose Redis does not answer
right now is another case: it has a store, and nothing here changes for it.

The gateway's own readiness answer tells the two apart: ``admission_cap_ledger``
is kept in the same Redis, and it is "absent" only on a gateway without one
("unavailable" when Redis is set but does not answer).
"""

from collections.abc import Mapping
from hashlib import sha256
from typing import Any

import httpx
from django.core.cache import cache

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.gateway_client import get_gateway_client

READ_TTL = 60
# The pages wait for this answer, so 2 seconds at most, and a gateway that did
# not answer is not asked again at once.
READY_TIMEOUT = httpx.Timeout(1.5, connect=0.5)
NOT_KNOWN_TTL = 10
NO_STORE_CODE = "approval_store_missing"
# Word for word as the console says it (approvals/approvalStore.js keeps the
# same words; change both together).
NO_STORE_MESSAGE = (
    "Approvals can't be turned on until whoever runs this deployment gives the "
    "gateway a Redis of its own that saves to disk."
)
_VALUES = {"yes": True, "no": False, "not known": None}


def _cache_key(gateway_url: str) -> str:
    # Fixed length, and no address in a cache key.
    scope = gateway_url.rstrip("/").encode()
    return f"agentcc:approval-store:v1:{sha256(scope).hexdigest()}"


def approval_store(*, fresh: bool = False) -> bool | None:
    """True or False as the gateway says it, None when it does not say.

    A read may be up to READ_TTL old, or NOT_KNOWN_TTL when the gateway did not
    say; a save asks again (``fresh``). Never raises: a gateway that is down,
    still starting or older than the answer is not one without a store.
    """
    try:
        client = get_gateway_client()
        key = _cache_key(client.base_url)
    except Exception:  # noqa: BLE001 - gateway client boundary: not known
        return None
    if not fresh:
        try:
            cached = cache.get(key)
        except Exception:  # noqa: BLE001 - a cache miss falls through
            cached = None
        if cached in _VALUES:
            return _VALUES[cached]
    try:
        ready = client.ready_check(timeout=READY_TIMEOUT)
    except Exception:  # noqa: BLE001 - external gateway status boundary: not known
        ready = None
    ledger = ready.get("admission_cap_ledger") if isinstance(ready, Mapping) else None
    says = {"ready": "yes", "unavailable": "yes", "absent": "no"}.get(
        str(ledger), "not known"
    )
    try:
        cache.set(key, says, timeout=NOT_KNOWN_TTL if says == "not known" else READ_TTL)
    except Exception:  # noqa: BLE001 - the cache only saves a call
        return _VALUES[says]
    return _VALUES[says]


def _rules(mcp: Any) -> dict[str, bool]:
    """Each virtual server of an mcp section that names an approval rule, and
    whether the rule is on."""
    if not isinstance(mcp, Mapping):
        return {}
    # As MCPOrgConfig reads the section: the snake-case field wins.
    servers = mcp.get("virtual_servers", mcp.get("virtualServers"))
    if not isinstance(servers, Mapping):
        return {}
    rules = {}
    for slug, entry in servers.items():
        approval = entry.get("approval") if isinstance(entry, Mapping) else None
        if isinstance(approval, Mapping) and "require" in approval:
            rules[slug] = approval["require"] not in (None, "", "none")
    return rules


def refused_switch_on(org, sent: Any) -> bool:
    """Whether ``sent``, an mcp section or a patch of one, switches approvals
    on for a virtual server of ``org`` on a gateway that has no store for them.

    A rule that is on already may be sent back or changed: it stays, its calls
    stay refused, and it can be switched off. Asks the gateway, so call it
    before a save takes its locks.
    """
    switched_on = {slug for slug, on in _rules(sent).items() if on}
    if not switched_on:
        return False
    stored = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
        .values_list("mcp", flat=True)
        .first()
    )
    before = _rules(stored)
    if all(before.get(slug) for slug in switched_on):
        return False
    return approval_store(fresh=True) is False
