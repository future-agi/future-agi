"""What the gateway does with a call of a tool through a virtual server, as far as
the virtual server's own settings decide it.

A small copy of agentcc-gateway/internal/mcp: vserver/compose.go (what is shown),
vserver/access.go (the rules), limits.go and approval_bindings.go (the approval).
Tests use it to compare two versions of one virtual server."""

import hashlib
import re

RUNS, WAITS, REFUSED = 2, 1, 0
# What the tools say about themselves: (read only, destructive).
TOOLS = {
    "read": (True, None),
    "get_x": (True, None),
    "write": (False, False),
    "drop": (False, True),
    # A sign that the name a client sees does not have.
    "go:now": (True, None),
    # A client sees the beginning of so long a name, and a checksum.
    "get_a_report_about_everything_that_happened_here_in_the_last_week_of_it": (
        True,
        None,
    ),
}


def matches(patterns, names):
    return any(
        re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), name)
        for pattern in patterns or []
        for name in names
    )


def seen_by_a_client(name):
    """Normalize in vserver/names.go."""
    seen = re.sub("[^A-Za-z0-9_.-]", "_", name or "")
    if len(seen) <= 64:
        return seen
    return f"{seen[:55]}_{hashlib.sha256(seen.encode()).hexdigest()[:8]}"


def _names(virtual_server, member, tool):
    """The forms include and exclude match, those an allow list matches, and
    those every other list does."""
    server, _, account = member.partition("@")
    refs = [f"{member}/{tool}"] + ([f"{server}/{tool}"] if account else [])
    default = seen_by_a_client(f"{member.replace('@', '_')}__{tool}")
    stable = [*refs, f"{server}_{tool}", default]
    flat = virtual_server.get("naming") == "flat"
    exposed = seen_by_a_client(tool) if flat else default
    for ref in refs:
        exposed = (
            seen_by_a_client(_override(virtual_server, ref).get("name")) or exposed
        )
    return refs, stable, [*stable, exposed]


def _override(virtual_server, ref):
    return (virtual_server.get("overrides") or {}).get(ref) or {}


def _is_about(match, caller):
    """``caller`` is a set of ids: its key, its agent, its user, its groups."""
    return all(not ids or caller & set(ids) for ids in (match or {}).values())


def decide(virtual_server, trusted, member, tool, caller=frozenset()):
    refs, stable, names = _names(virtual_server, member, tool)
    shown = virtual_server.get("tools") or {}
    if shown.get("include") and not matches(shown["include"], refs):
        return REFUSED
    if matches(shown.get("exclude"), refs):
        return REFUSED
    if any(_override(virtual_server, ref).get("hidden") for ref in refs):
        return REFUSED
    for rule in (virtual_server.get("access") or {}).get("rules") or []:
        if not _is_about(rule.get("match"), caller):
            continue
        if rule.get("allow") and not matches(rule["allow"], stable):
            return REFUSED
        if matches(rule.get("deny"), names):
            return REFUSED
    if _is_limited_to_zero(virtual_server.get("budgets") or {}, names):
        return REFUSED
    return WAITS if _needs_a_yes(virtual_server, trusted, member, tool, names) else RUNS


def _is_limited_to_zero(budgets, names):
    limits = [budgets.get("rpm_per_key"), budgets.get("max_tool_calls_per_run")]
    for pattern, limit in (budgets.get("per_tool") or {}).items():
        if matches([pattern], names):
            limits += [limit.get("rpm"), limit.get("max_calls_per_run")]
    return 0 in limits


def _needs_a_yes(virtual_server, trusted, member, tool, names):
    approval = virtual_server.get("approval") or {}
    rule = approval.get("require") or "none"
    if rule == "none":
        return False
    if rule == "listed":
        return matches(approval.get("tools"), names)
    if matches(approval.get("also_tools"), names):
        return True
    reads, destroys = TOOLS[tool]
    if destroys or not trusted[member.partition("@")[0]]:
        return True
    return not reads and (rule == "write" or destroys is None)
