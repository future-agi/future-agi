"""What a container-image build's four checks found, in words a customer can act on.

The harness words its check details for its own builder: digests, module names and raw tool
errors. `public_checks` turns them into one plain sentence per check. The only harness text it
passes on is the name of a scenario, which the environment's Scenarios tab shows too.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, TypedDict

from simulate.models import HostedHarnessConversationEvent, HostedHarnessJob
from simulate.services.harness_failure_attribution import sanitize_public_text

CHECK_NAMES: tuple[str, ...] = (
    "starts_from_pinned_image",
    "resets_to_same_state_twice",
    "reference_solution_passes",
    "wrong_answer_fails",
)

_DETAIL_MAX = 2000
_NAME_MAX = 80

# The builder tools that run the checks before they seal.
_SEALING_TOOLS = ("check_design", "finish_design")
_REFUSED = "container_world_unproved: refusing to seal unproved container world; failed checks: "
_FAILED_CHECK_RE = re.compile(rf"(?:^|, )({'|'.join(CHECK_NAMES)})(?= \(|, |$)")
# Advice to the builder that newer harnesses add below a repeated refusal.
_BUILDER_ADVICE_RE = re.compile(
    r"\n(?:This is refusal \d|check_design has failed \d).*", re.DOTALL
)


def checks_from_refusal(text: str) -> tuple[dict[str, str], dict[str, str]] | None:
    """The four results behind a refusal to seal, or None when the checks did not cause it.

    The harness always runs all four and names each one that failed, so the rest passed.
    """
    _, found, listed = str(text or "").partition(_REFUSED)
    if not found:
        return None
    listed = _BUILDER_ADVICE_RE.sub("", listed).strip()
    failed: list[re.Match[str]] = []
    for match in _FAILED_CHECK_RE.finditer(listed):
        # Listed in order: a name out of order is part of another check's detail.
        if not failed or CHECK_NAMES.index(match[1]) > CHECK_NAMES.index(failed[-1][1]):
            failed.append(match)
    if not failed:
        return None
    checks = dict.fromkeys(CHECK_NAMES, "passed")
    details: dict[str, str] = {}
    ends = [match.start() for match in failed[1:]] + [len(listed)]
    for match, end in zip(failed, ends, strict=True):
        checks[match[1]] = "failed"
        detail = listed[match.end() : end].strip().removeprefix("(").removesuffix(")")
        if detail:
            details[match[1]] = detail[:_DETAIL_MAX]
    return checks, details


def failed_build_checks(
    job: HostedHarnessJob,
) -> tuple[dict[str, str], dict[str, str]] | None:
    """The check results that kept `job` from publishing, or None when they did not.

    A build's result file says only that it stopped; the results are in what its last try at
    sealing answered.
    """
    payload = (
        HostedHarnessConversationEvent.no_workspace_objects.filter(
            conversation__job=job,
            kind="tool_result",
            payload__tool__in=_SEALING_TOOLS,
        )
        .order_by("-sequence")
        .values_list("payload", flat=True)
        .first()
    )
    if not isinstance(payload, Mapping) or not payload.get("is_error"):
        return None
    return checks_from_refusal(str(payload.get("text") or ""))


_PASSED: dict[str, str] = {
    "starts_from_pinned_image": "Started from the pinned digest.",
    "resets_to_same_state_twice": "Two resets gave the same data.",
    "reference_solution_passes": "The reference solution passed every scenario.",
    "wrong_answer_fails": "Doing nothing failed every scenario, as it should.",
}
_PASSED_COUNTED: dict[str, tuple[str, str]] = {
    "reference_solution_passes": (
        "The reference solution passed the only scenario.",
        "The reference solution passed all {count} scenarios.",
    ),
    "wrong_answer_fails": (
        "Doing nothing failed the only scenario, as it should.",
        "Doing nothing failed all {count} scenarios, as it should.",
    ),
}
_COUNT_RE = re.compile(r"\ball (\d+) authored scenarios\b")

_FAILED: dict[str, str] = {
    "starts_from_pinned_image": "The build could not start from the pinned image.",
    "resets_to_same_state_twice": "A reset did not bring back the same data.",
    "reference_solution_passes": "The reference solution did not pass every scenario.",
    "wrong_answer_fails": "A wrong answer was not caught.",
}
_NO_SCENARIOS = "There were no usable scenarios to test with."
# First phrase found in the harness's detail wins.
_FAILED_BECAUSE: dict[str, tuple[tuple[str, str], ...]] = {
    "starts_from_pinned_image": (
        ("does not match pinned", "The image's digest does not match the pinned one."),
        ("verification failed", "The pinned digest could not be confirmed."),
    ),
    "resets_to_same_state_twice": (
        ("scenario available", "There was no scenario to test a reset with."),
        ("mutating step ", "A tool call failed while testing the reset."),
        ("read step ", "A tool call failed while testing the reset."),
        (
            "did not change world state",
            "The test changed no data, so there was nothing to reset.",
        ),
    ),
    "reference_solution_passes": (("authored suite", _NO_SCENARIOS),),
    "wrong_answer_fails": (
        ("authored suite", _NO_SCENARIOS),
        (
            "no authored refusal scenario",
            "No scenario tests a request the agent should refuse.",
        ),
        ("authored refusal scenario", "A request that should be refused was not."),
    ),
}
_FAILED_ON: dict[str, tuple[re.Pattern[str], str]] = {
    "reference_solution_passes": (
        re.compile(
            r"(?:^|; )([^:;]+): (?:scenario has no |broken checks |unexecuted assumed steps "
            r"|not ready |reference solution failed |checks credited )"
        ),
        "The reference solution failed on {names}.",
    ),
    "wrong_answer_fails": (
        re.compile(
            r"(?:^|; )([^:;]+): (?:sub-goals vacuously passed |weak sub-goals passed "
            r"|checks passed without |negative controls passed )"
        ),
        "A wrong answer passed on {names}.",
    ),
}


def _named(names: list[str]) -> str:
    first = " ".join(sanitize_public_text(names[0]).split())
    if len(first) > _NAME_MAX:
        first = first[: _NAME_MAX - 1].rstrip() + "…"
    more = len(names) - 1
    if not more:
        return first
    return f"{first} and {more} more {'scenario' if more == 1 else 'scenarios'}"


def _passed_sentence(check: str, detail: str) -> str:
    counted = _PASSED_COUNTED.get(check)
    count = _COUNT_RE.search(detail)
    if counted is None or count is None:
        return _PASSED[check]
    one, many = counted
    return one if count[1] == "1" else many.format(count=count[1])


def _failed_sentence(check: str, detail: str) -> str:
    if check in _FAILED_ON:
        pattern, sentence = _FAILED_ON[check]
        # One scenario can be listed for more than one problem.
        if names := list(dict.fromkeys(pattern.findall(detail))):
            return sentence.format(names=_named(names))
    for phrase, sentence in _FAILED_BECAUSE[check]:
        if phrase in detail:
            return sentence
    return _FAILED[check]


class PublicChecks(TypedDict):
    checks: dict[str, str]
    check_details: dict[str, str]
    checks_passed: int
    checks_ran: bool


def any_check_ran(checks: Any) -> bool:
    """Whether any of the four checks has a result, passed or failed."""
    stored = checks if isinstance(checks, Mapping) else {}
    return any(stored.get(check, "not_run") != "not_run" for check in CHECK_NAMES)


def public_checks(checks: Any, details: Any, *, building: bool) -> PublicChecks:
    """Every check's result with one plain sentence for each that ran.

    While a build runs, the stored results belong to an earlier build, so none is shown.
    """
    stored = checks if isinstance(checks, Mapping) else {}
    said = details if isinstance(details, Mapping) else {}
    results: dict[str, str] = {}
    sentences: dict[str, str] = {}
    for check in CHECK_NAMES:
        result = "not_run" if building else str(stored.get(check) or "not_run")
        detail = str(said.get(check) or "")
        results[check] = result
        if result == "passed":
            sentences[check] = _passed_sentence(check, detail)
        elif result == "failed":
            sentences[check] = _failed_sentence(check, detail)
    return {
        "checks": results,
        "check_details": sentences,
        "checks_passed": sum(result == "passed" for result in results.values()),
        "checks_ran": any_check_ran(results),
    }
