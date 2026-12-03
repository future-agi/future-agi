"""The tags people put on an environment's scenarios: free-text labels, kept apart from the versioned suite."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, TypeVar

from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import QueryDict

from simulate.models import HostedHarnessJob, HostedHarnessScenario
from simulate.models.evidence_import import HarnessScenarioLabel
from simulate.models.harness_scenario_tags import HarnessScenarioTags
from simulate.services.hosted_harness import HostedHarnessError

if TYPE_CHECKING:
    from simulate.services.harness_scenarios import ScenarioRows

_Rows = TypeVar("_Rows", "QuerySet[HostedHarnessScenario]", "ScenarioRows")

MAX_TAGS_PER_SCENARIO = 20
MAX_TAG_LENGTH = 64
MAX_SCENARIOS_PER_CHANGE = 1000
FILTER_FIELD = "tags"
FILTER_LABEL = "Tags"


def _invalid(message: str) -> HostedHarnessError:
    return HostedHarnessError("scenario_tags_invalid", message, status_code=400)


def clean_tags(values: Iterable[Any]) -> list[str]:
    """The tags as stored: trimmed, without blanks or repeats, in the order given."""
    cleaned: list[str] = []
    for value in values:
        tag = str(value or "").strip()
        if not tag or tag in cleaned:
            continue
        if len(tag) > MAX_TAG_LENGTH:
            raise _invalid(f"A tag can be at most {MAX_TAG_LENGTH} characters")
        cleaned.append(tag)
    if len(cleaned) > MAX_TAGS_PER_SCENARIO:
        raise _invalid(f"A scenario can have at most {MAX_TAGS_PER_SCENARIO} tags")
    return cleaned


def known_keys(environment: HostedHarnessJob, keys: Iterable[str]) -> set[str]:
    """Which of ``keys`` the environment has, its open draft's included."""
    from simulate.services.harness_versioning.drafts import draft_keys

    wanted = {str(one) for one in keys}
    found = set(
        HostedHarnessScenario.no_workspace_objects.filter(
            job=environment, scenario_key__in=wanted
        ).values_list("scenario_key", flat=True)
    )
    if wanted - found:
        found.update(draft_keys(environment, wanted - found))
    return found


def require_known_scenarios(environment: HostedHarnessJob, keys: Iterable[str]) -> None:
    wanted = {str(one) for one in keys}
    unknown = sorted(wanted - known_keys(environment, wanted))
    if unknown:
        raise HostedHarnessError(
            "scenario_not_found",
            f"No scenario {unknown[0]} in this environment",
            status_code=404,
        )


def _rows(environment: HostedHarnessJob) -> QuerySet[HarnessScenarioTags]:
    return HarnessScenarioTags.no_workspace_objects.filter(environment=environment)


def _labels(environment: HostedHarnessJob) -> QuerySet[HarnessScenarioLabel]:
    return HarnessScenarioLabel.no_workspace_objects.filter(environment=environment)


def _normalized_stored_tags(tags: Iterable[Any] | None) -> list[str]:
    normalized: list[str] = []
    for one in tags or ():
        if not isinstance(one, str):
            continue
        cleaned = one.strip()
        if cleaned and cleaned not in normalized:
            normalized.append(cleaned)
    return normalized


def tags_by_key(
    environment: HostedHarnessJob, keys: Iterable[str]
) -> dict[str, list[str]]:
    wanted = list(keys)
    merged: dict[str, list[str]] = {}
    for source in (_labels(environment), _rows(environment)):
        for key, tags in source.filter(scenario_key__in=wanted).values_list(
            "scenario_key", "tags"
        ):
            held = merged.setdefault(key, [])
            for tag in _normalized_stored_tags(tags):
                if tag not in held:
                    held.append(tag)
    return {key: tags for key, tags in merged.items() if tags}


def environment_tags(environment: HostedHarnessJob) -> list[str]:
    """Every tag the environment's scenarios carry, for the picker and the filter."""
    seen: set[str] = set()
    for source in (_labels(environment), _rows(environment)):
        for tags in source.values_list("tags", flat=True):
            seen.update(_normalized_stored_tags(tags))
    return sorted(seen, key=str.casefold)


def hold_environment(environment: HostedHarnessJob) -> None:
    list(
        HostedHarnessJob.no_workspace_objects.select_for_update()
        .filter(id=environment.id)
        .values_list("id", flat=True)
    )


def _store(environment: HostedHarnessJob, key: str, tags: list[str]) -> None:
    if tags:
        HarnessScenarioTags.no_workspace_objects.update_or_create(
            environment=environment,
            scenario_key=key,
            defaults={"tags": tags},
        )
    else:
        _rows(environment).filter(scenario_key=key).delete()


def _store_label_tags(
    environment: HostedHarnessJob, key: str, tags: list[str]
) -> None:
    _labels(environment).filter(scenario_key=key).update(tags=tags)


def set_tags(environment: HostedHarnessJob, key: str, tags: Iterable[Any]) -> list[str]:
    cleaned = clean_tags(tags)
    require_known_scenarios(environment, [key])
    with transaction.atomic():
        hold_environment(environment)
        _labels(environment).filter(scenario_key=key).exclude(tags=[]).update(tags=[])
        _store(environment, key, cleaned)
    return cleaned


def change_tags(
    environment: HostedHarnessJob,
    keys: Iterable[str],
    *,
    add: Iterable[Any] = (),
    remove: Iterable[Any] = (),
) -> dict[str, list[str]]:
    """Add and remove tags on many scenarios at once; each scenario keeps the tags it had otherwise."""
    wanted = list(dict.fromkeys(str(one) for one in keys))
    if not wanted:
        raise _invalid("Pick at least one scenario")
    if len(wanted) > MAX_SCENARIOS_PER_CHANGE:
        raise _invalid(
            f"Tag at most {MAX_SCENARIOS_PER_CHANGE} scenarios in one change"
        )
    adding = clean_tags(add)
    dropping = set(clean_tags(remove))
    if not adding and not dropping:
        raise _invalid("Say which tags to add or remove")
    require_known_scenarios(environment, wanted)
    changed: dict[str, list[str]] = {}
    with transaction.atomic():
        hold_environment(environment)
        label_held = dict(
            _labels(environment)
            .filter(scenario_key__in=wanted)
            .values_list("scenario_key", "tags")
        )
        row_held = dict(
            _rows(environment)
            .filter(scenario_key__in=wanted)
            .values_list("scenario_key", "tags")
        )
        for key in wanted:
            label_before = _normalized_stored_tags(label_held.get(key))
            row_before = _normalized_stored_tags(row_held.get(key))
            combined_before = list(dict.fromkeys([*label_before, *row_before]))
            remaining = [one for one in combined_before if one not in dropping]
            next_tags = remaining + [one for one in adding if one not in remaining]
            if adding:
                after = clean_tags(next_tags)
            else:
                after = next_tags
            label_after = [one for one in label_before if one not in dropping]
            if label_after != list(label_held.get(key) or []):
                _store_label_tags(environment, key, label_after)
            label_after_set = set(label_after)
            row_after = [one for one in after if one not in label_after_set]
            if row_after != list(row_held.get(key) or []):
                _store(environment, key, row_after)
            changed[key] = after
    return changed


def _wanted(params: QueryDict, name: str) -> list[str]:
    return [one for one in params.getlist(name) if one not in (None, "")]


def filter_by_tags(
    environment: HostedHarnessJob,
    rows: _Rows,
    params: QueryDict,
) -> _Rows:
    """Keep the scenarios with any of the picked tags, then drop those with any `tags_not` tag."""
    from simulate.services.harness_scenarios import ScenarioRows

    picked = _wanted(params, FILTER_FIELD)
    refused = _wanted(params, f"{FILTER_FIELD}_not")
    if not picked and not refused:
        return rows

    def keys_with(tags: list[str]) -> set[str]:
        match = Q()
        for tag in tags:
            match |= Q(tags__contains=[tag])
        return {
            key
            for source in (_labels(environment), _rows(environment))
            for key in source.filter(match).values_list("scenario_key", flat=True)
        }

    keep = keys_with(picked) if picked else None
    drop = keys_with(refused) if refused else set()
    if isinstance(rows, ScenarioRows):
        return ScenarioRows(
            one
            for one in rows
            if (keep is None or one.scenario_key in keep)
            and one.scenario_key not in drop
        )
    if keep is not None:
        rows = rows.filter(scenario_key__in=keep)
    return rows.exclude(scenario_key__in=drop) if drop else rows


def tag_field(
    environment: HostedHarnessJob, rows: QuerySet[HostedHarnessScenario] | ScenarioRows
) -> dict[str, Any] | None:
    """The filter panel's Tags entry, counted over the searched suite; none when nothing is tagged."""
    keys = {str(one) for one in rows.values_list("scenario_key", flat=True)}
    counts: dict[str, int] = {}
    for tags in tags_by_key(environment, keys).values():
        for tag in tags:
            counts[tag] = counts.get(tag, 0) + 1
    if not counts:
        return None
    return {
        "value": FILTER_FIELD,
        "label": FILTER_LABEL,
        "type": "enum",
        "category": "scenario",
        "choices": [
            name
            for name, _ in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
        ],
        "counts": counts,
    }
