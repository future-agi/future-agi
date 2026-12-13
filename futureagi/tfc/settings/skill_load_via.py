"""Parse ``SKILLS_LOAD_VIA_DENYLIST``, the B7 kill switch for skill loads.

The value maps ``"*"`` (every workspace) or a workspace UUID to the
``fi.skill.load.via`` values whose ``skill.load`` rows every reader drops.
Pure: nothing here imports Django, so settings.py can parse the value at load
time and the query compiler can re-check the live setting by the same rules.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping

# Every ``fi.skill.load.via`` value an emitter may send (spec §1.4).
SKILL_LOAD_VIA_VALUES = frozenset(
    {
        "sdk.read_file",
        "sdk.read_all",
        "context.read",
        "deepagents.read",
        "explicit",
        "lock",
        "host.claude-code",
        "host.codex",
    }
)

ALL_WORKSPACES = "*"
_MUST_BE = "SKILLS_LOAD_VIA_DENYLIST must be"


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError(f"{_MUST_BE} a JSON object without duplicate keys")
    return dict(pairs)


def _scope_key(key: object) -> str:
    if key == ALL_WORKSPACES:
        return ALL_WORKSPACES
    try:
        return str(uuid.UUID(key))  # type: ignore[arg-type]
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(
            f'{_MUST_BE} keyed by "*" or a workspace UUID, not {key!r}'
        ) from exc


def parse_skill_load_via_denylist(
    value: str | Mapping | None,
) -> dict[str, tuple[str, ...]]:
    """Return ``{scope: sorted vias}``; raise ``ValueError`` on any doubt.

    Blank or ``{}`` denies nothing. Keys are normalised UUID text, so their
    case does not matter. Empty lists are dropped and the result is sorted,
    so it prints the same way every time. The output parses to itself.
    """
    if value is None:
        return {}
    if isinstance(value, str):
        if value.strip() in {"", "{}"}:
            return {}
        try:
            value = json.loads(value, object_pairs_hook=_reject_duplicate_keys)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{_MUST_BE} a JSON object") from exc
    if not isinstance(value, Mapping):
        raise ValueError(f"{_MUST_BE} a JSON object of via lists")
    result: dict[str, tuple[str, ...]] = {}
    seen: set[str] = set()
    for key, vias in value.items():
        scope = _scope_key(key)
        if scope in seen:
            raise ValueError(f"{_MUST_BE} a JSON object without duplicate keys")
        seen.add(scope)
        # A bare string would iterate as its characters.
        if not isinstance(vias, list | tuple):
            raise ValueError(f"{_MUST_BE} a list of via values for {scope!r}")
        unknown = sorted(
            repr(via)
            for via in vias
            if not isinstance(via, str) or via not in SKILL_LOAD_VIA_VALUES
        )
        if unknown:
            raise ValueError(
                f"{_MUST_BE} known via values; unknown {', '.join(unknown)}; "
                f"allowed {', '.join(sorted(SKILL_LOAD_VIA_VALUES))}"
            )
        if vias:
            result[scope] = tuple(sorted(set(vias)))
    return dict(sorted(result.items()))


def skill_load_via_denylist_digest(denylist: Mapping[str, tuple[str, ...]]) -> str:
    """A stable digest of a parsed denylist, or "" when it denies nothing.

    Result caches and drilldown handles that hold load-derived answers key on
    it, so adding or lifting an entry reads as a miss, never as an answer
    computed under the old list. "" keeps their pre-B7 keys unchanged.
    """
    if not denylist:
        return ""
    canonical = json.dumps(
        {scope: sorted(vias) for scope, vias in denylist.items()},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
