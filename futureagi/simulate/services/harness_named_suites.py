"""Write services for versioned, pinned-revision named scenario suites."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from simulate.models.harness_named_suites import (
    MAX_NAMED_SUITES_PER_ENVIRONMENT,
    MAX_SCENARIO_KEY_LENGTH,
    MAX_SCENARIOS_PER_SUITE,
    MAX_SUITE_DESCRIPTION_LENGTH,
    MAX_SUITE_NAME_LENGTH,
    HarnessNamedSuite,
    HarnessNamedSuiteMember,
)
from simulate.models.hosted_harness import HostedHarnessJob
from simulate.selectors.harness_named_suites import (
    NamedSuiteItem,
    current_scenario_revisions,
    get_named_suite,
    serialize_named_suite,
)
from simulate.services.harness_scenario_tags import (
    archived_keys,
    hold_environment,
    require_known_scenarios,
)
from simulate.services.hosted_harness import HostedHarnessError


def _invalid(message: str) -> HostedHarnessError:
    return HostedHarnessError("named_suite_invalid", message, status_code=400)


def _not_found() -> HostedHarnessError:
    return HostedHarnessError(
        "named_suite_not_found",
        "No named suite with that id in this environment",
        status_code=404,
    )


def _duplicate_name(name: str) -> HostedHarnessError:
    return HostedHarnessError(
        "named_suite_already_exists",
        f"A suite named '{name}' already exists in this environment",
        status_code=409,
    )


def _clean_name(value: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise _invalid("Suite name cannot be blank")
    if len(cleaned) > MAX_SUITE_NAME_LENGTH:
        raise _invalid(f"Suite name can be at most {MAX_SUITE_NAME_LENGTH} characters")
    return cleaned


def _clean_description(value: str) -> str:
    cleaned = str(value or "").strip()
    if len(cleaned) > MAX_SUITE_DESCRIPTION_LENGTH:
        raise _invalid(
            f"Suite description can be at most {MAX_SUITE_DESCRIPTION_LENGTH} characters"
        )
    return cleaned


def _clean_keys(values: Iterable[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        key = str(value or "").strip()
        if not key or key in seen:
            continue
        if len(key) > MAX_SCENARIO_KEY_LENGTH:
            raise _invalid(
                f"A scenario key can be at most {MAX_SCENARIO_KEY_LENGTH} characters"
            )
        seen.add(key)
        cleaned.append(key)
    if len(cleaned) > MAX_SCENARIOS_PER_SUITE:
        raise _invalid(
            f"A suite can contain at most {MAX_SCENARIOS_PER_SUITE} scenarios"
        )
    return cleaned


def _require_non_archived_scenarios(
    environment: HostedHarnessJob, keys: Iterable[str]
) -> None:
    require_known_scenarios(environment, keys)
    archived = sorted(archived_keys(environment, keys))
    if archived:
        raise _invalid(
            f"Archived scenarios cannot be added to a named suite ({archived[0]})"
        )


def create_named_suite(
    *,
    environment: HostedHarnessJob,
    name: str,
    description: str = "",
    scenario_keys: Iterable[str] = (),
    user: Any = None,
) -> NamedSuiteItem:
    """Create a versioned named suite pinned at each scenario's current revision."""
    cleaned_name = _clean_name(name)
    cleaned_description = _clean_description(description)
    cleaned_keys = _clean_keys(scenario_keys)

    # shortcut: hash published revisions before locking the environment to avoid holding row locks during hashing.
    revisions = current_scenario_revisions(
        environment=environment,
        scenario_keys=cleaned_keys,
    )

    with transaction.atomic():
        hold_environment(environment)
        if cleaned_keys:
            _require_non_archived_scenarios(environment, cleaned_keys)
        existing_count = HarnessNamedSuite.no_workspace_objects.filter(
            environment=environment
        ).count()
        if existing_count >= MAX_NAMED_SUITES_PER_ENVIRONMENT:
            raise HostedHarnessError(
                "named_suite_limit_exceeded",
                f"An environment can have at most {MAX_NAMED_SUITES_PER_ENVIRONMENT} named suites",
                status_code=400,
            )
        if HarnessNamedSuite.no_workspace_objects.filter(
            environment=environment,
            name=cleaned_name,
        ).exists():
            raise _duplicate_name(cleaned_name)

        suite = HarnessNamedSuite.no_workspace_objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            name=cleaned_name,
            description=cleaned_description,
            version=1,
            created_by=user,
        )
        members = [
            HarnessNamedSuiteMember(
                named_suite=suite,
                scenario_key=key,
                pinned_suite_version_id=(
                    revisions[key]["suite_version_id"] if key in revisions else None
                ),
                pinned_revision=(
                    revisions[key]["revision"] if key in revisions else None
                ),
                pinned_digest=(revisions[key]["digest"] if key in revisions else ""),
            )
            for key in cleaned_keys
        ]
        if members:
            HarnessNamedSuiteMember.no_workspace_objects.bulk_create(members)

    return serialize_named_suite(
        suite=suite,
        members=members,
        current_revisions=revisions,
    )


def update_named_suite(
    *,
    environment: HostedHarnessJob,
    suite_id: UUID,
    name: str | None = None,
    description: str | None = None,
    add_keys: Iterable[str] = (),
    remove_keys: Iterable[str] = (),
    pin_latest_keys: Iterable[str] = (),
) -> NamedSuiteItem:
    """Update suite metadata, add/remove members, or re-pin members to latest revision."""
    cleaned_name = _clean_name(name) if name is not None else None
    cleaned_description = (
        _clean_description(description) if description is not None else None
    )
    keys_to_add = _clean_keys(add_keys)
    keys_to_remove = _clean_keys(remove_keys)
    keys_to_pin = _clean_keys(pin_latest_keys)

    add_set = set(keys_to_add)
    remove_set = set(keys_to_remove)
    pin_set = set(keys_to_pin)
    overlap = (add_set & remove_set) | (add_set & pin_set) | (remove_set & pin_set)
    if overlap:
        raise _invalid(
            "A scenario key cannot appear in more than one of add_keys, remove_keys, or pin_latest_keys"
        )

    # shortcut: hash published revisions before locking the environment to avoid holding row locks during hashing.
    revisions = current_scenario_revisions(
        environment=environment,
        scenario_keys=[*keys_to_add, *keys_to_pin],
    )

    with transaction.atomic():
        hold_environment(environment)
        if keys_to_add:
            _require_non_archived_scenarios(environment, keys_to_add)
        suite = HarnessNamedSuite.no_workspace_objects.filter(
            environment=environment,
            id=suite_id,
        ).first()
        if suite is None:
            raise _not_found()

        if cleaned_name is not None and cleaned_name != suite.name:
            if (
                HarnessNamedSuite.no_workspace_objects.filter(
                    environment=environment,
                    name=cleaned_name,
                )
                .exclude(id=suite.id)
                .exists()
            ):
                raise _duplicate_name(cleaned_name)

        existing_members = {
            member.scenario_key: member
            for member in HarnessNamedSuiteMember.no_workspace_objects.filter(
                named_suite=suite
            )
        }

        unknown_pin = [key for key in keys_to_pin if key not in existing_members]
        if unknown_pin:
            raise HostedHarnessError(
                "named_suite_member_not_found",
                f"Scenario {unknown_pin[0]} is not a member of this suite",
                status_code=404,
            )

        changed = False
        now = timezone.now()

        removable = [key for key in keys_to_remove if key in existing_members]
        if removable:
            HarnessNamedSuiteMember.no_workspace_objects.filter(
                named_suite=suite,
                scenario_key__in=removable,
            ).update(deleted=True, deleted_at=now, updated_at=now)
            for key in removable:
                existing_members.pop(key, None)
            changed = True

        new_keys = [key for key in keys_to_add if key not in existing_members]
        if len(existing_members) + len(new_keys) > MAX_SCENARIOS_PER_SUITE:
            raise _invalid(
                f"A suite can contain at most {MAX_SCENARIOS_PER_SUITE} scenarios"
            )

        if new_keys:
            created_members = [
                HarnessNamedSuiteMember(
                    named_suite=suite,
                    scenario_key=key,
                    pinned_suite_version_id=(
                        revisions[key]["suite_version_id"] if key in revisions else None
                    ),
                    pinned_revision=(
                        revisions[key]["revision"] if key in revisions else None
                    ),
                    pinned_digest=(
                        revisions[key]["digest"] if key in revisions else ""
                    ),
                )
                for key in new_keys
            ]
            HarnessNamedSuiteMember.no_workspace_objects.bulk_create(created_members)
            changed = True

        members_to_update: list[HarnessNamedSuiteMember] = []
        for key in keys_to_pin:
            member = existing_members[key]
            snapshot = revisions.get(key)
            if snapshot is None:
                continue
            next_suite_version_id = snapshot["suite_version_id"]
            next_revision = snapshot["revision"]
            next_digest = snapshot["digest"]
            if (
                member.pinned_suite_version_id != next_suite_version_id
                or member.pinned_revision != next_revision
                or member.pinned_digest != next_digest
            ):
                member.pinned_suite_version_id = next_suite_version_id
                member.pinned_revision = next_revision
                member.pinned_digest = next_digest
                member.updated_at = now
                members_to_update.append(member)
                changed = True

        if members_to_update:
            HarnessNamedSuiteMember.no_workspace_objects.bulk_update(
                members_to_update,
                [
                    "pinned_suite_version",
                    "pinned_revision",
                    "pinned_digest",
                    "updated_at",
                ],
            )

        if cleaned_name is not None and cleaned_name != suite.name:
            suite.name = cleaned_name
            changed = True
        if cleaned_description is not None and cleaned_description != suite.description:
            suite.description = cleaned_description
            changed = True

        if changed:
            suite.version += 1
            suite.save(update_fields=["name", "description", "version", "updated_at"])

    updated = get_named_suite(environment=environment, suite_id=suite.id)
    if updated is None:
        raise _not_found()
    return updated


def delete_named_suite(
    *,
    environment: HostedHarnessJob,
    suite_id: UUID,
) -> None:
    """Soft-delete a named suite and its active memberships."""
    with transaction.atomic():
        hold_environment(environment)
        suite = HarnessNamedSuite.no_workspace_objects.filter(
            environment=environment,
            id=suite_id,
        ).first()
        if suite is None:
            raise _not_found()

        now = timezone.now()
        HarnessNamedSuiteMember.no_workspace_objects.filter(named_suite=suite).update(
            deleted=True, deleted_at=now, updated_at=now
        )
        suite.deleted = True
        suite.deleted_at = now
        suite.save(update_fields=["deleted", "deleted_at", "updated_at"])


def remove_scenarios_from_named_suites(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
    removed_at: datetime | None = None,
) -> int:
    """Soft-delete active named-suite memberships for archived or dropped scenarios."""
    keys = list(dict.fromkeys(str(key) for key in scenario_keys if key))
    if not keys:
        return 0
    timestamp = removed_at or timezone.now()
    return HarnessNamedSuiteMember.no_workspace_objects.filter(
        named_suite__environment_id=environment.id,
        named_suite__deleted=False,
        scenario_key__in=keys,
        deleted=False,
    ).update(
        deleted=True,
        deleted_at=timestamp,
        updated_at=timestamp,
    )
