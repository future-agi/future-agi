"""The train/test split of a ready environment: one per ready release, the same for every
organization, and never moved.

A ready environment's suite is a system release sealed by agent-learning-kit. A release
sealed since ALK owns the split rule carries it as `splits.json` at the suite root
(`{"rule", "splits"}`), and a copy carries its parent's file unchanged. A release sealed
before that has no file, so the platform applies the same rule ALK would on a re-seal: the
split of every scorable scenario of the root suite, seeded by the suite's name. Either way
the split depends on the release alone, so each organization's lock of an environment
built from it tests the same scenarios.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

from django.db import transaction
from django.db.models import F, Q

from simulate.models import HarnessReleaseLock, HarnessSuiteRelease
from simulate.models.harness_versioning import TaskSplit
from simulate.services.hosted_harness import (
    HostedHarnessError,
    grades_nothing,
    has_sub_goal_catalogue,
    sub_goal_catalogue,
)

SPLITS = "splits.json"
CATALOGUE = "sub_goals.json"


def ready_root(suite: HarnessSuiteRelease) -> HarnessSuiteRelease | None:
    """The ready suite ``suite`` descends from, itself included; None for any other
    lineage. A chat edit's suite names its parent, so the root of that chain is the one it
    started from. A copy (Customize) is a root of its own that names the suite it was
    designed from as `metadata.template_suite`, so a copy's ready suite is that one's."""
    seen: set[str] = set()
    current: HarnessSuiteRelease | None = suite
    while current is not None and current.digest not in seen:
        seen.add(current.digest)
        root = current
        while (parent := root.parent) is not None:
            root = parent
        if root.organization_id is None:
            return root
        template = ((root.manifest or {}).get("metadata") or {}).get("template_suite")
        current = (
            # A copy is designed from a suite its organization can use: a ready one, or
            # its own copy of one.
            HarnessSuiteRelease._base_manager.filter(
                Q(organization__isnull=True) | Q(organization_id=root.organization_id),
                digest=str(template),
                deleted=False,
            )
            .order_by(F("organization_id").asc(nulls_first=True))
            .first()
            if isinstance(template, str) and template
            else None
        )
    return None


def _declared(body: bytes) -> dict[str, str]:
    """The split a `splits.json` declares, as ALK reads it: any rule's split is taken as
    declared, but anything but train or test is refused."""
    try:
        document = json.loads(body)
    except ValueError as exc:
        raise _unreadable(f"{SPLITS} is not JSON") from exc
    splits = document.get("splits") if isinstance(document, dict) else None
    if not isinstance(splits, dict) or not all(
        isinstance(key, str) and value in (TaskSplit.TRAIN, TaskSplit.TEST)
        for key, value in splits.items()
    ):
        raise _unreadable(f"{SPLITS} does not map scenarios to train or test")
    return dict(splits)


def _unreadable(reason: str) -> HostedHarnessError:
    return HostedHarnessError(
        "lock_not_ready",
        f"The ready environment's split can't be read ({reason}), so it can't be locked.",
        status_code=409,
    )


def suite_splits(
    name: str, manifest: dict[str, Any], read: Callable[[str], bytes | None]
) -> dict[str, str]:
    """A root suite's split, scenario key to split: its `splits.json` when it has one,
    else the rule over its scorable scenarios seeded by ``name``, as ALK seals a root
    suite. ``read`` returns a suite file by its path in the release, or None."""
    from simulate.services.harness_versioning.locked_versions import (
        Task,
        _category,
        plan_splits,
    )

    declared = read(SPLITS)
    if declared is not None:
        return _declared(declared)
    catalogue_body = read(CATALOGUE)
    try:
        raw_sub_goals = (
            (json.loads(catalogue_body) or {}).get("sub_goals")
            if catalogue_body
            else None
        )
        catalogue = sub_goal_catalogue(raw_sub_goals)
        has_catalogue = has_sub_goal_catalogue(raw_sub_goals)
        from simulate.services.harness_releases import scenario_document_path

        tasks = []
        for entry in manifest.get("scenarios") or []:
            body = read(scenario_document_path(entry))
            if body is None:
                raise _unreadable("a scenario file is missing")
            scenario = json.loads(body)
            if grades_nothing(
                scenario.get("sub_goals"), catalogue, has_catalogue=has_catalogue
            ):
                continue
            key = str(entry["key"])
            tasks.append(
                Task(
                    uuid.uuid5(uuid.NAMESPACE_URL, key),
                    key,
                    _category(scenario.get("use_case")),
                )
            )
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise _unreadable("its scenarios are not readable") from exc
    plan = plan_splits(tasks, {}, name)
    return {task.key: plan.splits[task.scenario_id] for task in tasks}


def release_splits(root: HarnessSuiteRelease) -> dict[str, str]:
    """Published assignments are authoritative for every workspace lock.

    Older, unpublished releases retain their cached split. Serialize that first
    read with publication so publishing cannot change a split already in use.
    """
    from simulate.services.harness_releases import _download, archive_files

    published = HarnessReleaseLock._base_manager.filter(suite_id=root.pk).first()
    if published is not None:
        return dict(published.document["splits"])
    cached = (
        HarnessSuiteRelease._base_manager.filter(pk=root.pk)
        .values_list("splits", flat=True)
        .get()
    )
    if cached is not None:
        return dict(cached)
    with transaction.atomic():
        current = HarnessSuiteRelease._base_manager.select_for_update().get(pk=root.pk)
        published = HarnessReleaseLock._base_manager.filter(suite=current).first()
        if published is not None:
            return dict(published.document["splits"])
        if current.splits is not None:
            return dict(current.splits)
        try:
            files = archive_files(_download(current.object_key))
        except HostedHarnessError as exc:
            raise _unreadable("its archive is unavailable") from exc
        splits = suite_splits(current.name, current.manifest or {}, files.get)
        current.splits = splits
        current.save(update_fields=["splits"])
        root.splits = splits
        return splits
