"""How a connected agent fits a ready environment, before anything is built (catalogue.md,
"Use with my agent").

Each world tool is paired with one of the agent's own tools: the same name is a match, a
tool that does the same job is suggested by a model reading both tools' descriptions and
arguments (or, without a model, by how alike their names read) for the person to review, the
rest are Not available. A scenario can be measured only when every tool its reference solution
calls is paired, as the adaptation's proof later decides (`binding_trajectories.
derive_trajectories` in agent-learning-kit), so a pairing the person changes is counted again at
once. The same model reads the agent's instructions against the world's rules and flags each
conflict with the instruction quoted; a quote the instructions don't hold is dropped.
"""

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import httpx
import structlog
from django.core.cache import cache

from accounts.models.organization import Organization
from simulate.models import (
    AgentVersion,
    HarnessSuiteRelease,
    HostedHarnessJob,
)
from simulate.services.harness_environment import _TERMINAL_FAILED
from simulate.services.harness_releases import (
    _chain,
    _download,
    _error,
    _visible,
    adaptation_of,
    archive_files,
    connects,
    is_public_benchmark_suite,
    open_adaptation_recovery,
    open_approval,
    organization_agent_version,
    scenario_documents,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import platform_model_gateway
from simulate.services.provider_profile import (
    CONNECTOR_PROVIDERS,
    profile_digest,
    profile_document,
    profile_for_version,
)

logger = structlog.get_logger(__name__)

# A suggestion or a policy check is kept a day per agent profile and world: neither changes
# unless one of them does, and both digests are in the key.
_CACHE_SECONDS = 24 * 60 * 60
# This call is made inside a request, so the request has one short budget for it, the retry
# included (`_ask_model`), and it is made by one request at a time (`_one_at_a_time`). A request
# that runs out, or finds another already asking, is answered by names instead of waiting.
_MODEL_BUDGET_SECONDS = 12.0
_FLIGHT_SECONDS = int(_MODEL_BUDGET_SECONDS) + 5
# Pairing tools needs little thinking: at low effort the model answers as well, in a fraction
# of the time it takes by default. A pairing the model didn't answer is not asked again for a
# while, so each change the person makes isn't held up by it.
_PAIRING_EFFORT = "low"
_UNANSWERED_SECONDS = 2 * 60

# Where a fit has got, kept while the page polls it (`FitProgress`).
_PROGRESS_SECONDS = 10 * 60
FIT_STEPS = (
    ("agent", "Reading your agent's tools"),
    ("map", "Mapping tools"),
    ("count", "Counting the cases it can measure"),
)


def _progress_key(organization: Organization, progress_id: str) -> str:
    # Kept per organization, so one organization never reads another's fit. A UUID reads the
    # same in either case.
    return f"harness-fit:progress:{organization.id}:{progress_id.lower()}"


class FitProgress:
    """Where one fit has got, step by step: each step pending, running, done, skipped or failed,
    with a word on what it found or why it failed. Kept in the cache under an id the page makes,
    so the page can read it (`fit_progress`) while the fit request is still running. Without an
    id nothing is kept."""

    def __init__(
        self,
        key: str | None,
        *,
        organization_id: Any = None,
        workspace_id: Any = None,
        progress_id: str | None = None,
    ):
        self.key = key
        self.organization_id = organization_id
        self.workspace_id = workspace_id
        self.progress_id = progress_id
        self.steps = [
            {"key": step, "label": label, "state": "pending", "detail": None}
            for step, label in FIT_STEPS
        ]
        self._save()

    @classmethod
    def silent(cls) -> "FitProgress":
        return cls(None)

    @classmethod
    def for_request(
        cls,
        organization: Organization,
        progress_id: str | None,
        *,
        workspace: Any = None,
    ) -> "FitProgress":
        if not progress_id:
            return cls(None)
        return cls(
            _progress_key(organization, progress_id),
            organization_id=organization.id,
            workspace_id=getattr(workspace, "id", None),
            progress_id=progress_id,
        )

    def state(self) -> dict[str, Any]:
        running = next((s for s in self.steps if s["state"] == "running"), None)
        return {
            "steps": self.steps,
            "done": sum(s["state"] in ("done", "skipped") for s in self.steps),
            "total": len(self.steps),
            "current": running["key"] if running else None,
            "failed": any(s["state"] == "failed" for s in self.steps),
        }

    def _save(self) -> None:
        if self.key:
            current_state = self.state()
            cache.set(self.key, current_state, _PROGRESS_SECONDS)
            if self.organization_id is not None and self.progress_id:
                from simulate.utils.websocket_notifications import (
                    EnvironmentUpdateResource,
                    notify_environment_update,
                )

                notify_environment_update(
                    organization_id=self.organization_id,
                    workspace_id=self.workspace_id,
                    resource=EnvironmentUpdateResource.RELEASE_FIT,
                    progress_id=self.progress_id,
                    state="failed" if current_state["failed"] else "running",
                    stage=current_state["current"],
                )

    def _mark(self, step: str, state: str, detail: str | None) -> None:
        for one in self.steps:
            if one["key"] == step:
                one["state"], one["detail"] = state, detail
        self._save()

    def start(self, step: str, detail: str | None = None) -> None:
        self._mark(step, "running", detail)

    def done(self, step: str, detail: str | None = None) -> None:
        self._mark(step, "done", detail)

    def skip(self, step: str, detail: str | None = None) -> None:
        self._mark(step, "skipped", detail)

    def failed(self, reason: str, step: str | None = None) -> None:
        """`step` failed for `reason`; by default the step under way (the first not finished,
        if none is). Only the first failure is kept."""
        if any(s["state"] == "failed" for s in self.steps):
            return
        found = next(
            (
                s
                for s in self.steps
                if s["key"] == step or (step is None and s["state"] == "running")
            ),
            next((s for s in self.steps if s["state"] == "pending"), None),
        )
        if found is not None:
            self._mark(str(found["key"]), "failed", reason)


def fit_progress(organization: Organization, progress_id: str) -> dict[str, Any] | None:
    """Where the fit the page asked for under `progress_id` has got; None before it starts."""
    progress = cache.get(_progress_key(organization, progress_id))
    return progress if isinstance(progress, dict) else None


# Verbs that say what a tool does; two tools that read alike share one of these groups.
_VERBS = (
    {"get", "read", "fetch", "show", "detail", "details", "info", "lookup"},
    {"find", "search", "list", "query"},
    {"check", "verify", "validate", "confirm"},
    {"create", "add", "new", "open", "make"},
    {"update", "change", "edit", "set"},
    {"cancel", "void"},
    {"delete", "remove"},
)
_VERB_WORDS = set().union(*_VERBS)
# The least a suggestion must score: one shared noun, or a shared verb and argument.
_SUGGEST_AT = 1.5


def _words(name: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    words = [w.lower() for w in re.split(r"[^A-Za-z0-9]+", spaced) if w]
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words]


def _parameters(tool: dict[str, Any]) -> list[str]:
    return list(((tool.get("parameters") or {}).get("properties") or {}).keys())


def _score(agent_tool: dict[str, Any], world_tool: dict[str, Any]) -> float:
    """How alike two tools read: shared nouns, a shared kind of action and shared arguments,
    less the world tool's nouns the agent's name never mentions."""
    agent_words, world_words = (
        set(_words(agent_tool["name"])),
        set(_words(world_tool["name"])),
    )
    agent_nouns, world_nouns = agent_words - _VERB_WORDS, world_words - _VERB_WORDS
    verbs = any(agent_words & group and world_words & group for group in _VERBS)
    arguments = sum(
        any(
            a == w or w.startswith(f"{a}_") or a in _words(w)
            for w in _parameters(world_tool)
        )
        for a in _parameters(agent_tool)
    )
    return (
        2 * len(agent_nouns & world_nouns)
        + (0.5 if verbs else 0)
        + arguments
        - 0.5 * len(world_nouns - agent_nouns)
    )


def same_names(
    agent_tools: list[dict[str, Any]], world_tools: list[dict[str, Any]]
) -> dict[str, str | None]:
    """World tool → the agent tool with the same name, read without casing or separators
    (`getOrder` is `get_order`), or None. A plural is another name: `getTransactions` lists
    what `get_transaction` reads one of."""
    by_name: dict[str, str] = {}
    for tool in agent_tools:
        by_name.setdefault(_plain(tool["name"]), tool["name"])
    return {tool["name"]: by_name.get(_plain(tool["name"])) for tool in world_tools}


def _plain(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def suggested_pairing(
    agent_tools: list[dict[str, Any]], world_tools: list[dict[str, Any]]
) -> dict[str, str | None]:
    """World tool → the agent tool it is paired with: the same name first, then the closest
    reading pairs, each tool used once."""
    pairing = same_names(agent_tools, world_tools)
    free = {tool["name"]: tool for tool in agent_tools}
    for name in pairing.values():
        free.pop(name or "", None)
    candidates = sorted(
        (
            (_score(agent, world), world["name"], agent["name"])
            for world in world_tools
            if pairing[world["name"]] is None
            for agent in free.values()
        ),
        key=lambda item: -item[0],
    )
    for score, world, agent in candidates:
        if score < _SUGGEST_AT:
            break
        if pairing[world] is None and agent in free:
            pairing[world] = agent
            del free[agent]
    return pairing


@dataclass(frozen=True)
class _SolutionRoute:
    tools: frozenset[str]

    @classmethod
    def from_steps(cls, steps: list[dict[str, Any]]) -> "_SolutionRoute":
        return cls(frozenset(str(step["tool"]) for step in steps))


@lru_cache(maxsize=32)
def _solution_tools(
    object_key: str, suite_json: str
) -> tuple[tuple[str, str, tuple[_SolutionRoute, ...]], ...]:
    """Allowed tool routes; optional reference arguments are not capabilities.

    Keep sealed reference values and field names out of the public fit response.
    """
    files = archive_files(_download(object_key))
    return tuple(
        (
            document["scenario_key"],
            str(document.get("name") or document["scenario_key"]),
            tuple(
                _SolutionRoute.from_steps(route)
                for route in (
                    document.get("solution") or [],
                    *(document.get("alternatives") or []),
                )
            ),
        )
        for document in scenario_documents(json.loads(suite_json), files.__getitem__)
    )


def _schema_fixed_value(schema: Any) -> bool:
    """A binding can supply an explicit schema default or a single allowed value."""
    return isinstance(schema, dict) and (
        "default" in schema
        or isinstance(schema.get("enum"), list)
        and len(schema["enum"]) == 1
    )


def _field_key(name: str) -> str:
    # Preserve ordinary identifier renames (order_id -> order, approvalId -> approval_id)
    # without guessing that unrelated fields such as text can carry an approval.
    words = _words(name)
    return "_".join(words[:-1] if words and words[-1] == "id" else words)


def _missing_fields(required: set[str], available: list[str]) -> list[str]:
    return sorted(
        name
        for name in required
        if name not in available
        and sum(_field_key(name) == _field_key(other) for other in available) != 1
    )


def is_chat_endpoint_agent(agent_version) -> bool:
    """A self-hosted HTTP chat endpoint (an "others" text agent with an http(s) URL). It has no
    tools of its own, so the world's tools stay unpaired and the agent is reached by its URL."""
    definition = getattr(agent_version, "agent_definition", None)
    if definition is None:
        return False
    connector = str(getattr(definition, "provider", "") or "").strip().lower()
    agent_type = str(getattr(definition, "agent_type", "") or "").strip().lower()
    endpoint_url = str(getattr(definition, "websocket_url", "") or "").strip()
    return (
        connector == "others"
        and agent_type == "text"
        and endpoint_url.startswith(("http://", "https://"))
    )


def agent_of(agent_version, *, allow_empty_tools: bool = False) -> dict[str, Any]:
    """The agent as its provider defines it: its own tools (bindable), its platform actions,
    its instructions and the digest of the profile they were read from. A code agent is defined
    by the reading of its code."""
    from simulate.services import harness_code_agents
    from simulate.services.harness_releases import http_chat_digest

    if harness_code_agents.is_code_agent(agent_version):
        return harness_code_agents.agent_of(
            agent_version, allow_empty_tools=allow_empty_tools
        )
    if is_chat_endpoint_agent(agent_version):
        definition = agent_version.agent_definition
        endpoint_url = str(getattr(definition, "websocket_url", "") or "").strip()
        instructions = str(getattr(definition, "description", "") or "").strip()
        model_name = str(getattr(definition, "model", "") or "").strip()
        chat_config: dict[str, Any] = {"url": endpoint_url}
        if model_name:
            chat_config["model"] = model_name
        if instructions:
            chat_config["target_system_prompt"] = instructions
        return {
            "tools": [],
            "platform_actions": [],
            "instructions": instructions,
            "digest": http_chat_digest(chat_config),
        }
    definition = agent_version.agent_definition
    connector = str(definition.provider or "").strip().lower()
    provider = CONNECTOR_PROVIDERS.get(connector)
    profile = profile_for_version(agent_version) if provider else None
    if provider is None or profile is None:
        raise _error(
            "agent_tools_unavailable",
            "this agent's tools can't be read from its provider",
            409,
        )
    modality = "voice" if definition.agent_type == "voice" else "chat"
    document = profile_document(
        provider, str(definition.assistant_id or ""), profile, modality=modality
    )
    tools = document.get("tools") or []
    return {
        "tools": [tool for tool in tools if tool.get("kind") != "builtin"],
        "platform_actions": [tool for tool in tools if tool.get("kind") == "builtin"],
        "instructions": "\n\n".join(
            str(unit.get("instructions") or "")
            for unit in document.get("behaviour") or []
        ).strip(),
        "digest": profile_digest(profile),
    }


def _world_digest(suite) -> str:
    return ":".join(release.digest for release in _chain(suite))


def _post(url: str, *, timeout: float, **options: Any) -> httpx.Response:
    """`httpx.post` in `timeout` seconds overall: httpx's own timeout is for each phase, so a
    slow connection followed by a slow answer would wait several of them."""
    worker = ThreadPoolExecutor(max_workers=1)
    try:
        return worker.submit(httpx.post, url, timeout=timeout, **options).result(
            timeout
        )
    except FutureTimeoutError as exc:
        raise httpx.TimeoutException("the fit's model budget is spent") from exc
    finally:
        worker.shutdown(wait=False)


def _ask_model(
    task: str,
    material: dict[str, Any],
    *,
    effort: str | None = None,
) -> dict[str, Any]:
    """One JSON answer from the model the environment builder uses, through AgentCC, within
    `_MODEL_BUDGET_SECONDS`. `effort` is how hard a Gemini model thinks first (`reasoning_effort`);
    unset, the model decides."""
    url, key = platform_model_gateway()
    model = (
        os.environ.get("ALK_HARNESS_MODEL")
        or os.environ.get("ALK_HOSTED_AGENTCC_MODEL")
        or "vertex_ai/gemini-3.7-flash"
    )
    body = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": task},
            {"role": "user", "content": json.dumps(material)},
        ],
        **(
            {"reasoning_effort": effort} if effort and "gemini" in model.lower() else {}
        ),
    }
    # One retry: a dropped connection or a gateway hiccup is common. Both tries share the one
    # budget, so the request never waits longer than it in total.
    deadline = time.monotonic() + _MODEL_BUDGET_SECONDS
    for attempt in (1, 2):
        remaining = deadline - time.monotonic()
        if remaining < 1:
            raise httpx.TimeoutException("the fit's model budget is spent")
        try:
            response = _post(
                f"{url}/v1/chat/completions",
                timeout=remaining,
                json=body,
                headers={"Authorization": f"Bearer {key}"},
            )
        except httpx.TransportError:
            if attempt == 2:
                raise
            continue
        if attempt == 2 or not (
            response.status_code == 429 or response.status_code >= 500
        ):
            break
    response.raise_for_status()
    try:
        text = response.json()["choices"][0]["message"]["content"]
        answer = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    except (AttributeError, LookupError, TypeError) as exc:
        raise ValueError("the model's answer has no text") from exc
    if not isinstance(answer, dict):
        raise ValueError("the model's answer is not a JSON object")
    return answer


class _Busy(Exception):
    """Another request is already asking the model this question."""


def _one_at_a_time(
    key: str, task: str, material: dict[str, Any], **options: Any
) -> dict[str, Any]:
    """`_ask_model`, by one request at a time per cache key: concurrent cold requests do not
    each hold a worker on the same call. The others raise `_Busy` and answer without the model;
    the next request after this one finds its answer cached."""
    if not cache.add(f"{key}:asking", 1, _FLIGHT_SECONDS):
        raise _Busy
    try:
        return _ask_model(task, material, **options)
    finally:
        cache.delete(f"{key}:asking")


_PAIRING_TASK = (
    "You pair a customer's agent tools with a test world's tools. For each agent tool, name "
    "every world tool whose job it does (the same action on the same thing), judged by "
    "descriptions and arguments, not only names: usually one, but a coarse tool that does "
    "several jobs (for example reporting a lost card and disputing a charge) pairs with each. "
    "Use each world tool at most once and leave an agent tool out when no world tool does its "
    'job. Answer JSON: {"pairs": [{"agent": agent tool name, "world": world tool name, '
    '"reason": one short sentence}]}, one entry per world tool.'
)
_CONFLICTS_TASK = (
    "You compare a customer's agent instructions with the rules a test world grades it on. List "
    "every rule the instructions contradict, or ignore where the rule needs the agent to act "
    "(for example a different notice period, no identity check, a different hand-off). Quote "
    "the instruction exactly as written; an ignored rule quotes the instruction that should "
    'have covered it. Answer JSON: {"conflicts": [{"rule": rule id, "agent": exact '
    "quote}]}, an empty list when there are none."
)


def _describe(tool: dict[str, Any]) -> dict[str, Any]:
    """A tool as the model reads it: its arguments by type, the required ones named."""
    schema = tool.get("parameters") or {}
    properties = schema.get("properties") if isinstance(schema, dict) else None
    return {
        "name": tool["name"],
        "description": str(tool.get("description") or "")[:400],
        "arguments": {
            name: (spec or {}).get("type") if isinstance(spec, dict) else None
            for name, spec in (
                properties if isinstance(properties, dict) else {}
            ).items()
        },
        "required": list(schema.get("required") or [])
        if isinstance(schema, dict)
        else [],
    }


def model_pairing(
    agent: dict[str, Any],
    world_tools: list[dict[str, Any]],
    world_digest: str,
    progress: FitProgress | None = None,
) -> dict[str, str | None]:
    """World tool → agent tool, as the model pairs them in one call over every tool, or by names
    when it can't answer. The same names always pair, and when every world tool has its
    namesake the model isn't asked."""
    progress = progress or FitProgress.silent()
    progress.start("map")
    if not world_tools or not agent["tools"]:
        return _mapped(progress, {tool["name"]: None for tool in world_tools})
    pairing = same_names(agent["tools"], world_tools)
    if all(pairing.values()):
        return _mapped(progress, pairing)
    # v4: compact descriptions, at low effort.
    key = f"harness-fit:pairing:v4:{agent['digest']}:{world_digest}"
    found = cache.get(key)
    if found is None and cache.get(f"{key}:unanswered"):
        return _mapped(progress, suggested_pairing(agent["tools"], world_tools))
    if found is None:
        try:
            answer = _one_at_a_time(
                key,
                _PAIRING_TASK,
                {
                    "world_tools": [_describe(tool) for tool in world_tools],
                    "agent_tools": [_describe(tool) for tool in agent["tools"]],
                },
                effort=_PAIRING_EFFORT,
            )
            found = [one for one in answer.get("pairs") or [] if isinstance(one, dict)]
            cache.set(key, found, _CACHE_SECONDS)
        except (
            _Busy,
            HostedHarnessError,
            httpx.HTTPError,
            KeyError,
            ValueError,
            TypeError,
        ) as exc:
            logger.warning("harness_fit_pairing_by_names", world=world_digest)
            if not isinstance(exc, _Busy):
                cache.set(f"{key}:unanswered", 1, _UNANSWERED_SECONDS)
            return _mapped(progress, suggested_pairing(agent["tools"], world_tools))
    names = {tool["name"] for tool in agent["tools"]}
    for one in found:
        world, agent_tool = str(one.get("world") or ""), str(one.get("agent") or "")
        if pairing.get(world, "") is None and agent_tool in names:
            pairing[world] = agent_tool
    return _mapped(progress, pairing)


def _mapped(
    progress: FitProgress, pairing: dict[str, str | None]
) -> dict[str, str | None]:
    # Only real pairs count as mapped: a world tool left without one is not.
    progress.done(
        "map", f"{sum(1 for a in pairing.values() if a)} of {len(pairing)} tools mapped"
    )
    return pairing


def _normalized(text: str) -> str:
    return " ".join(text.lower().split())


def release_conflicts(suite, agent_version) -> dict[str, Any]:
    """Where the agent's instructions conflict with the rules the world grades it on, each with
    the instruction quoted. `checked` is false when the model couldn't answer."""
    agent = agent_of(agent_version)
    rules = {
        rule["id"]: rule
        for release in _chain(suite)
        for rule in (release.policy or {}).get("rules") or []
    }
    # Only the rules on the agent's behaviour can conflict with its instructions; the world
    # enforces its invariants and settings itself. A world that doesn't class its rules
    # offers them all.
    behaviour = {i: r for i, r in rules.items() if r.get("class") == "agent_policy"}
    rules = behaviour or rules
    key = f"harness-fit:conflicts:{agent['digest']}:{_world_digest(suite)}"
    found = cache.get(key)
    if found is None:
        if not agent["instructions"]:
            return {"checked": True, "conflicts": []}
        try:
            answer = _one_at_a_time(
                key,
                _CONFLICTS_TASK,
                {
                    "rules": [
                        {"id": i, "text": r.get("text")} for i, r in rules.items()
                    ],
                    "instructions": agent["instructions"],
                },
            )
            found = [
                one for one in answer.get("conflicts") or [] if isinstance(one, dict)
            ]
            cache.set(key, found, _CACHE_SECONDS)
        except (
            _Busy,
            HostedHarnessError,
            httpx.HTTPError,
            KeyError,
            ValueError,
            TypeError,
        ):
            logger.warning(
                "harness_fit_conflicts_unchecked", world=_world_digest(suite)
            )
            return {"checked": False, "conflicts": []}
    instructions = _normalized(agent["instructions"])
    conflicts, seen = [], set()
    for one in found:
        rule, quote = str(one.get("rule") or ""), str(one.get("agent") or "").strip()
        # A quote the instructions don't hold is the model's, not the agent's: dropped.
        if (
            rule in rules
            and quote
            and _normalized(quote) in instructions
            and rule not in seen
        ):
            seen.add(rule)
            conflicts.append(
                {"rule": rule, "policy": rules[rule].get("text") or "", "agent": quote}
            )
    return {"checked": True, "conflicts": conflicts}


def _world_tools(suite) -> list[dict[str, Any]]:
    return list(
        {
            t["name"]: t
            for r in _chain(suite)
            for t in (r.tools or [])
            if isinstance(t, dict) and t.get("name")
        }.values()
    )


def resolved_pairing(
    suite,
    agent_version,
    edits: dict[str, str | None] | None = None,
    *,
    agent: dict[str, Any] | None = None,
    progress: FitProgress | None = None,
) -> dict[str, str | None]:
    """The complete pairing, every world tool onto one of the agent's or onto none: the
    suggestion with the person's `edits` applied. This one map is what the fit shows, what the
    adaptation stores and what the binding is held to.

    Every edit is checked: its world tool is the world's and its agent tool is the agent's. One
    agent tool may stand in for several world tools: a coarse tool (one that locks a card and
    opens a dispute) is bound with a step to each, as ALK's routed binding allows."""
    agent = agent or agent_of(agent_version)
    names = {tool["name"] for tool in agent["tools"]}
    paired = model_pairing(
        agent, _world_tools(suite), _world_digest(suite), progress=progress
    )
    edits = dict(edits or {})
    problems = [
        f"{world!r} is not one of this world's tools"
        for world in edits
        if world not in paired
    ]
    problems += [
        f"{world}: {agent_tool!r} is not one of the agent's tools"
        for world, agent_tool in edits.items()
        if agent_tool is not None and agent_tool not in names
    ]
    if problems:
        raise _error("pairing_invalid", "; ".join(problems), 400)
    paired.update({world: edits[world] for world in edits})
    return paired


def _frozen_pairing(
    stored: Any, world_tools: list[dict[str, Any]], names: set[str]
) -> dict[str, str | None] | None:
    """The complete pairing an adaptation stored, when it still names exactly this world's
    tools and the agent's; None for an adaptation stored before pairings were complete."""
    if not isinstance(stored, dict) or set(stored) != {t["name"] for t in world_tools}:
        return None
    if any(value is not None and value not in names for value in stored.values()):
        return None
    return dict(stored)


def release_fit(
    suite,
    agent_version,
    pairing: dict[str, str | None] | None = None,
    *,
    frozen: bool = False,
    progress: FitProgress | None = None,
) -> dict[str, Any]:
    """The pairing table, the cases it can measure and the agent's platform actions. `pairing`
    is the person's edits over the suggestion (`resolved_pairing`), or, with `frozen`, the
    complete map an adaptation stored, shown as it was reviewed and never suggested again.
    `progress` follows each step, and names the one that failed and why."""
    progress = progress or FitProgress.silent()
    try:
        return _release_fit(suite, agent_version, pairing, frozen, progress)
    except HostedHarnessError as exc:
        progress.failed(exc.message)
        raise
    except Exception:
        progress.failed("Something went wrong on our side. Try again.")
        raise


def _release_fit(
    suite: HarnessSuiteRelease,
    agent_version: AgentVersion,
    pairing: dict[str, str | None] | None,
    frozen: bool,
    progress: FitProgress,
) -> dict[str, Any]:
    progress.start("agent")
    world_tools = _world_tools(suite)
    is_http_chat = is_chat_endpoint_agent(agent_version)
    allow_empty_tools = is_public_benchmark_suite(suite) or is_http_chat
    agent = agent_of(agent_version, allow_empty_tools=allow_empty_tools)
    agent_tools, platform_actions = agent["tools"], agent["platform_actions"]
    progress.done("agent", f"{len(agent_tools)} tools")
    names = {tool["name"] for tool in agent_tools}
    paired = _frozen_pairing(pairing, world_tools, names) if frozen else None
    if paired:
        progress.skip("map", "Mapped when it was reviewed")
    else:
        try:
            paired = resolved_pairing(
                suite, agent_version, pairing, agent=agent, progress=progress
            )
        except HostedHarnessError as exc:
            # The person's own pairing is checked once the tools are mapped.
            progress.failed(exc.message, "map")
            raise
    reached = {world for world, agent_tool in paired.items() if agent_tool}
    progress.start("count")
    scenarios = _solution_tools(
        suite.object_key, json.dumps(suite.manifest, sort_keys=True)
    )
    tools_by_name = {tool["name"]: tool for tool in agent_tools}
    available = {
        name: _parameters(tools_by_name[agent_tool]) if agent_tool else []
        for name, agent_tool in paired.items()
    }
    required = {
        tool["name"]: {
            name
            for name in (tool.get("parameters") or {}).get("required") or []
            if not _schema_fixed_value(
                (tool.get("parameters") or {}).get("properties", {}).get(name, {})
            )
        }
        for tool in world_tools
    }
    # Coverage is per route, not the union of every case's fields. An ordinary reply
    # remains measurable even when the approval-dependent reply cannot be measured.
    if is_http_chat:
        # HTTP chat endpoints execute in `conversation_only` mode without tool patching.
        measurable = {key for key, _name, _routes in scenarios}
        requires_mapping_review = False
    else:
        measurable = {
            key
            for key, _name, routes in scenarios
            if any(
                route.tools <= reached
                and all(
                    not _missing_fields(required[name], available[name])
                    for name in route.tools
                )
                for route in routes
            )
        }
        # Missing tools can leave cases unscorable. A paired route with missing inputs
        # needs a reviewed binding; ALK must not silently discard a failed proof.
        requires_mapping_review = any(
            key not in measurable and any(route.tools <= reached for route in routes)
            for key, _name, routes in scenarios
        )
    from simulate.models import HarnessReleaseLock

    published = HarnessReleaseLock._base_manager.filter(suite=suite).first()
    split_coverage = None
    if published is not None:
        assignments = published.document["splits"]
        split_coverage = {
            split: {
                "runnable": sum(
                    key in measurable
                    for key, assigned in assignments.items()
                    if assigned == split
                ),
                "total": sum(assigned == split for assigned in assignments.values()),
            }
            for split in ("train", "test")
        }
    progress.done(
        "count",
        f"{len(measurable)} of {len(scenarios)} cases",
    )
    return {
        "split_coverage": split_coverage,
        "requires_mapping_review": requires_mapping_review,
        "agent": {
            "name": agent_version.agent_definition.agent_name,
            "version": agent_version.version_name or f"v{agent_version.version_number}",
        },
        "agent_tools": [{"name": t["name"]} for t in agent_tools],
        "rows": [
            {
                "world": tool["name"],
                "agent": paired[tool["name"]],
                "missing_fields": _missing_fields(
                    required[tool["name"]], available[tool["name"]]
                ),
                "kind": (
                    "missing"
                    if not paired[tool["name"]]
                    else "matched"
                    if paired[tool["name"]] == tool["name"]
                    else "mapped"
                ),
            }
            for tool in world_tools
        ],
        "platform_actions": [
            {"name": t["name"], "description": t.get("description")}
            for t in platform_actions
        ],
        "total": len(scenarios),
        "unmeasured": [
            {"key": key, "title": name}
            for key, name, routes in scenarios
            if key not in measurable
        ],
    }


def adaptation_state(job: HostedHarnessJob) -> str:
    """Where an adaptation stands (`ADAPTATION_STATES`). A binding recorded but not composed
    (`conversation_only`) made no environment, so it reads as failed."""
    result = (job.payload.get("metadata") or {}).get("adaptation_result") or {}
    if job.state in _TERMINAL_FAILED or (
        job.state == HostedHarnessJob.State.COMPLETED and result.get("compose")
    ):
        return "failed"
    if job.state == HostedHarnessJob.State.COMPLETED:
        return "ready"
    if open_adaptation_recovery(job) is not None:
        return "needs_input"
    if open_approval(job) is not None:
        return "awaiting_approval"
    return "building" if (adaptation_of(job) or {}).get("approved_at") else "checking"


def adaptation_failure(
    job: HostedHarnessJob, *, audience: str = "customer"
) -> dict[str, Any] | None:
    """Why a failed adaptation failed: its job's failure, or why its binding wasn't composed."""
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        public_failure,
        public_failure_for_dict,
    )

    result = (job.payload.get("metadata") or {}).get("adaptation_result") or {}
    raw = job.failure or result.get("compose")
    if attribution_enabled() and audience != "staff" and raw:
        return (
            public_failure(job)
            if job.failure
            else public_failure_for_dict(raw, can_retry=False)
        )
    return raw


# Endings the person chose in the chat (cancel, or change the mapping or agent): not retried.
_ENDED_BY_THE_PERSON = frozenset(
    {"adaptation_declined", "adaptation_revision_requested"}
)


def adaptation_retry(job: HostedHarnessJob, suite) -> dict[str, Any] | None:
    """What starts a failed adaptation again (`POST harness-adaptations/`): the same ready
    environment, agent version and reviewed pairing. None unless the job itself failed."""
    if job.state != HostedHarnessJob.State.FAILED or (
        (job.failure or {}).get("code") in _ENDED_BY_THE_PERSON
    ):
        return None
    adaptation = adaptation_of(job) or {}
    request: dict[str, Any] = {
        "suite_id": str(suite.id),
        "agent_version_id": str(adaptation["agent_version_id"]),
        "name": str(
            ((job.payload or {}).get("metadata") or {}).get("name")
            or job.name
            or "Adaptation"
        ),
        "mode": adaptation.get("mode") or "review",
    }
    if adaptation.get("pairing"):
        request["pairing"] = adaptation["pairing"]
    if adaptation.get("target_id"):
        request["environment_id"] = adaptation["target_id"]
    return request


def connect_status(
    environment: HostedHarnessJob, *, audience: str = "customer"
) -> dict[str, Any] | None:
    """The newest connect of an agent onto `environment`, so a closed connect drawer can be
    found again. Only a Build from scratch environment takes one (`connect_target`)."""
    if not isinstance(
        ((environment.payload or {}).get("metadata") or {}).get("design"), dict
    ):
        return None
    job = connects(environment).order_by("-created_at", "-id").first()
    if job is None:
        return None
    state = adaptation_state(job)
    version_id = (adaptation_of(job) or {}).get("agent_version_id")
    version = (
        AgentVersion._base_manager.filter(id=version_id)
        .select_related("agent_definition")
        .first()
        if version_id
        else None
    )
    return {
        "job_id": str(job.id),
        "state": state,
        "agent": {
            "id": str(version.agent_definition_id),
            "name": version.agent_definition.agent_name or None,
            "version_id": str(version.id),
            "version": version.version_name or f"v{version.version_number}",
        }
        if version is not None
        else None,
        "failure": (
            adaptation_failure(job, audience=audience) if state == "failed" else None
        ),
    }


def adaptation_design(job, *, audience: str = "customer") -> dict[str, Any]:
    """Review the design: what an adaptation takes from the ready world, the pairing the person
    chose and the cases it measures, and where it stands. Nothing is built until it's approved."""
    adaptation = adaptation_of(job) or {}
    organization = job.organization
    suite = _visible(HarnessSuiteRelease, organization, adaptation["suite"]["digest"])
    agent_version = organization_agent_version(
        organization, job.workspace, adaptation["agent_version_id"]
    )
    environment = _chain(suite)[-1]
    catalogue = (environment.manifest.get("metadata") or {}).get("catalogue") or {}
    rules = (environment.policy or {}).get("rules") or []
    result = (job.payload.get("metadata") or {}).get("adaptation_result") or {}
    state = adaptation_state(job)
    question = open_approval(job)
    recovery = open_adaptation_recovery(job)
    return {
        "state": state,
        "failure": (
            adaptation_failure(job, audience=audience) if state == "failed" else None
        ),
        "retry": adaptation_retry(job, suite),
        "composition_id": result.get("composition_id"),
        "recovery": recovery if state == "needs_input" else None,
        "ready_environment_id": str(environment.id),
        "agent": {
            "name": agent_version.agent_definition.agent_name,
            "version": agent_version.version_name or f"v{agent_version.version_number}",
        },
        "world": {
            "name": environment.name,
            "title": catalogue.get("title") or environment.name,
            "summary": catalogue.get("summary") or "",
            "channel": catalogue.get("channel") or "chat",
            "release": environment.digest,
            "records": catalogue.get("records") or {},
            "tools": [
                {"name": t["name"], "description": t.get("description")}
                for t in environment.tools
            ],
            "rules": [
                {"id": r["id"], "text": r.get("text") or ""}
                for r in rules
                if r.get("class") == "agent_policy"
            ],
            "people": sorted(
                {str(p.get("name")) for p in suite.personas if p.get("name")}
            ),
        },
        "suite": suite.name,
        "scenarios": [
            {"key": key, "title": title}
            for key, title, _routes in _solution_tools(
                suite.object_key, json.dumps(suite.manifest, sort_keys=True)
            )
        ],
        "fit": release_fit(
            suite, agent_version, adaptation.get("pairing"), frozen=True
        ),
        "conflicts": release_conflicts(suite, agent_version),
        "check": question.get("data") if question is not None else None,
    }
