"""How a connected agent fits a ready environment, before anything is built (catalogue.md,
"Use with my agent").

Each world tool is paired with one of the agent's own tools: the same name is a match, a
tool that does the same job is suggested for the person to review, the rest are Not available.
Rules pair what they can tell apart (`harness_tool_matching`: names, actions, arguments and
descriptions); only the world tools they can't decide go to a model, in one call, each with its
closest candidates. Without a model those take what the rules would. A scenario can be measured only when every tool its reference solution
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
from simulate.services import harness_tool_matching
from simulate.services.harness_environment import _TERMINAL_FAILED
from simulate.services.harness_releases import (
    _chain,
    _download,
    _error,
    _visible,
    adaptation_of,
    archive_files,
    connects,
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
# The undecided pairs are a short choice among a few candidates: the model answers it with
# little thinking, in a fraction of the time it takes by default. A pairing the model didn't
# answer is not asked again for a while, so each change the person makes isn't held up by it.
_PAIRING_EFFORT = "low"
_UNANSWERED_SECONDS = 2 * 60

# Where a fit has got, kept while the page polls it (`FitProgress`).
_PROGRESS_SECONDS = 10 * 60
FIT_STEPS = (
    ("agent", "Reading your agent's tools"),
    ("map", "Mapping tools"),
    ("check", "Checking unclear pairs"),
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

    def __init__(self, key: str | None):
        self.key = key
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
        cls, organization: Organization, progress_id: str | None
    ) -> "FitProgress":
        return cls(_progress_key(organization, progress_id) if progress_id else None)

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
            cache.set(self.key, self.state(), _PROGRESS_SECONDS)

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


@lru_cache(maxsize=32)
def _solution_tools(
    object_key: str, suite_json: str
) -> tuple[tuple[str, str, tuple[frozenset, ...]], ...]:
    """(key, name, the tools each of its routes calls) per scenario: the reference solution
    first, then every alternative route the scenario allows. The binding proof scores a
    scenario on any of them, so the fit counts it the same way. A sealed suite never changes
    under its object key."""
    files = archive_files(_download(object_key))
    return tuple(
        (
            document["scenario_key"],
            str(document.get("name") or document["scenario_key"]),
            tuple(
                frozenset(str(step.get("tool")) for step in route or [])
                for route in (
                    document.get("solution") or [],
                    *(document.get("alternatives") or []),
                )
            ),
        )
        for document in scenario_documents(json.loads(suite_json), files.__getitem__)
    )


def agent_of(agent_version) -> dict[str, Any]:
    """The agent as its provider defines it: its own tools (bindable), its platform actions,
    its instructions and the digest of the profile they were read from. A code agent is defined
    by the reading of its code."""
    from simulate.services import harness_code_agents

    if harness_code_agents.is_code_agent(agent_version):
        return harness_code_agents.agent_of(agent_version)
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
    "You pair a customer's agent tools with a test world's tools. Each world tool lists its "
    "candidates, the agent tools that might do its job. For each world tool choose the candidate "
    "that does the same job (the same action on the same thing), judged by descriptions and "
    "arguments, or null when none does. Names that read alike can do different jobs; a "
    "candidate that lacks an argument can still do the job. A coarse agent tool that does "
    "several jobs (for example locking a card and disputing its charges) may be chosen for each "
    "world tool it does. `paired` lists the pairs already made. Answer JSON: "
    '{"pairs": [{"world": world tool name, "agent": candidate name or null}]}, one entry per '
    "world tool."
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
    """World tool → agent tool. The rules pair what they can tell apart; the world tools they
    leave undecided go to the model together, each with its candidates, and without a model take
    what the rules would. The same names always pair."""
    progress = progress or FitProgress.silent()
    progress.start("map")
    matching = harness_tool_matching.match_tools(agent["tools"], world_tools)
    pairing = {world: pair.agent for world, pair in matching.pairs.items()}
    undecided = {pair.world: pair for pair in matching.undecided}
    # Only real pairs count as mapped: a world tool the rules left without one is not.
    progress.done(
        "map", f"{sum(1 for a in pairing.values() if a)} of {len(pairing)} tools mapped"
    )
    if not undecided:
        progress.skip("check", "Nothing left unclear")
        return pairing
    progress.start("check", f"{len(undecided)} unclear")
    # v3: only the world tools the rules leave undecided, each with its candidates.
    key = f"harness-fit:pairing:v3:{agent['digest']}:{world_digest}"
    found = cache.get(key)
    if found is None and cache.get(f"{key}:unanswered"):
        pairing.update({world: pair.fallback for world, pair in undecided.items()})
        progress.done("check", "Paired by the rules: the model didn't answer")
        return pairing
    if found is None:
        by_name = {tool["name"]: tool for tool in agent["tools"]}
        shown = sorted(
            {name for pair in undecided.values() for name in pair.candidates}
        )
        try:
            answer = _one_at_a_time(
                key,
                _PAIRING_TASK,
                {
                    "world_tools": [
                        {
                            **_describe(tool),
                            "candidates": undecided[tool["name"]].candidates,
                        }
                        for tool in world_tools
                        if tool["name"] in undecided
                    ],
                    "agent_tools": [_describe(by_name[name]) for name in shown],
                    "paired": {w: a for w, a in pairing.items() if a},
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
            logger.warning("harness_fit_pairing_by_rules", world=world_digest)
            if not isinstance(exc, _Busy):
                cache.set(f"{key}:unanswered", 1, _UNANSWERED_SECONDS)
            pairing.update({world: pair.fallback for world, pair in undecided.items()})
            progress.done("check", "Paired by the rules: the model didn't answer")
            return pairing
    for one in found:
        world, agent_tool = str(one.get("world") or ""), one.get("agent")
        if world in undecided and agent_tool in undecided[world].candidates:
            pairing[world] = agent_tool
    progress.done("check")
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
    return list({t["name"]: t for r in _chain(suite) for t in r.tools}.values())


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
    agent = agent_of(agent_version)
    agent_tools, platform_actions = agent["tools"], agent["platform_actions"]
    progress.done("agent", f"{len(agent_tools)} tools")
    world_tools = _world_tools(suite)
    names = {tool["name"] for tool in agent_tools}
    paired = _frozen_pairing(pairing, world_tools, names) if frozen else None
    if paired:
        progress.skip("map", "Mapped when it was reviewed")
        progress.skip("check")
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
    from simulate.models import HarnessReleaseLock

    published = HarnessReleaseLock._base_manager.filter(suite=suite).first()
    split_coverage = None
    if published is not None:
        measurable = {
            key
            for key, _name, routes in scenarios
            if any(route <= reached for route in routes)
        }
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
        f"{sum(any(route <= reached for route in routes) for _k, _n, routes in scenarios)}"
        f" of {len(scenarios)} cases",
    )
    return {
        "split_coverage": split_coverage,
        "agent": {
            "name": agent_version.agent_definition.agent_name,
            "version": agent_version.version_name or f"v{agent_version.version_number}",
        },
        "agent_tools": [{"name": t["name"]} for t in agent_tools],
        "rows": [
            {
                "world": tool["name"],
                "agent": paired[tool["name"]],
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
            if not any(route <= reached for route in routes)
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


def adaptation_failure(job: HostedHarnessJob) -> dict[str, Any] | None:
    """Why a failed adaptation failed: its job's failure, or why its binding wasn't composed."""
    result = (job.payload.get("metadata") or {}).get("adaptation_result") or {}
    return job.failure or result.get("compose")


def connect_status(environment: HostedHarnessJob) -> dict[str, Any] | None:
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
        "failure": adaptation_failure(job) if state == "failed" else None,
    }


def adaptation_design(job) -> dict[str, Any]:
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
        "failure": adaptation_failure(job) if state == "failed" else None,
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
