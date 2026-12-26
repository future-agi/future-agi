"""Tests for public_versions(), preview validation, catalog serialization, and leak prevention."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from jsonschema import Draft202012Validator

from omega_hub.models import Publisher
from simulate.models import (
    EnvHubEntry,
    EnvHubEvalCard,
    EnvHubReplay,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)
from simulate.selectors.env_hub import (
    is_public_version,
    public_eval_cards_for_version,
    public_latest_versions,
    public_notice_entry,
    public_replays_for_version,
    public_version_for_ref,
    public_versions,
    public_versions_for_ref,
)
from simulate.serializers.env_hub import (
    CATALOG_SCHEMA_ID,
    CATALOG_SCHEMA_PATH,
    CatalogDataSource,
    CatalogEntryStatus,
    CatalogGroup,
    CatalogHosting,
    CatalogLicenseScope,
    CatalogTier,
    CatalogValidationError,
    derive_suite_data_source,
    load_catalog_schema,
    manifest_sources_for_releases,
    serialize_catalog,
    serialize_catalog_entry,
    serialize_notice_entry,
    validate_catalog_document,
    validate_catalog_entry,
    withheld_summary_for_version,
)
from simulate.services.env_hub.preview import (
    ALLOWED_WITHHELD_KINDS,
    MAX_INSTRUCTION_CHARS,
    MAX_PREVIEW_BYTES,
    MAX_PREVIEW_TASKS,
    PREVIEW_KEYS,
    TASK_CARD_KEYS,
    WITHHELD_SUMMARY_KEYS,
    EnvPreview,
    PreviewSplit,
    PreviewValidationError,
    TaskCard,
    WithheldKind,
    WithheldSummary,
    build_preview,
    build_withheld_summary,
    preview_json_bytes,
    validate_preview,
    validate_task_card,
    validate_withheld_summary,
)
from simulate.services.public_benchmark_runtime import (
    SOURCE_MODE_BUNDLED_SUITE,
    SOURCE_MODE_PINNED_ARCHIVE,
    VERIFICATION_MODE_BUNDLED_SUITE,
)

pytestmark = pytest.mark.django_db

ENVIRONMENT_DIGEST = "sha256:" + ("1" * 64)
SUITE_DIGEST = "sha256:" + ("2" * 64)
BENCH_ENVIRONMENT_DIGEST = "sha256:" + ("3" * 64)
BENCH_SUITE_DIGEST = "sha256:" + ("4" * 64)
PACKAGE_DIGEST = "sha256:" + ("a" * 64)
ARCHIVE_SHA256 = "sha256:" + ("b" * 64)
PARENT_PACKAGE_DIGEST = "sha256:" + ("c" * 64)


def _sample_task_card(**overrides: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "id": "train-001",
        "title": "Refund a duplicate charge",
        "split": PreviewSplit.TRAIN.value,
        "instruction": "A customer was charged twice for one order. Find the order and refund the duplicate.",
        "category": "billing",
        "modalities": ["text"],
        "tools": ["find_order", "refund"],
    }
    card.update(overrides)
    return card


def _create_publisher(
    organization,
    *,
    handle: str,
    tier: str = Publisher.Tier.OFFICIAL,
    display_name: str = "Future AGI",
    website: str = "https://github.com/future-agi",
    suspended_at=None,
    erased_at=None,
    deleted: bool = False,
) -> Publisher:
    owner_org = None if erased_at is not None else organization
    publisher = Publisher.objects.create(
        handle=handle,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=owner_org,
        display_name=display_name,
        website=website,
        tier=tier,
        suspended_at=suspended_at,
        erased_at=erased_at,
    )
    if deleted:
        Publisher.all_objects.filter(pk=publisher.pk).update(deleted=True)
        publisher.refresh_from_db()
    return publisher


def _create_entry(
    publisher: Publisher,
    *,
    name: str,
    visibility: str = EnvHubEntry.Visibility.PUBLIC,
    status: str = EnvHubEntry.Status.LISTED,
    owner_org=None,
    title: str = "Sample support desk",
    summary: str = "Customer support environment over a live database.",
    deleted: bool = False,
) -> EnvHubEntry:
    entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name=name,
        visibility=visibility,
        owner_org=owner_org,
        title=title,
        summary=summary,
        status=status,
    )
    if deleted:
        EnvHubEntry.all_objects.filter(pk=entry.pk).update(deleted=True)
        entry.refresh_from_db()
    return entry


def _create_version(
    entry: EnvHubEntry,
    *,
    version: str = "1.0.0",
    semver_key: str = "000001.000000.000000",
    set_latest: bool = True,
    published: bool = True,
    deleted: bool = False,
    **overrides: Any,
) -> EnvHubVersion:
    now = timezone.now()
    defaults: dict[str, Any] = {
        "entry": entry,
        "version": version,
        "semver_key": semver_key,
        "packaging_kind": EnvHubVersion.Packaging.RELEASE_PAIR,
        "runtime_kind": "postgres_world",
        "license_spdx": "Apache-2.0",
        "license_notice": "Licensed under the Apache License, Version 2.0.",
        "commercial_safe": True,
        "byo_only": False,
        "domain": "customer_support",
        "modalities": ["text", "tools"],
        "task_count": 40,
        "split_counts": {"train": 30, "test": 10},
        "certification_status": EnvHubVersion.Certification.CERTIFIED,
        "certified_at": now - timedelta(days=1),
        "environment_digest": ENVIRONMENT_DIGEST,
        "suite_digest": SUITE_DIGEST,
        "answer_exposure": EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM,
        "preview": {"tasks": [_sample_task_card()]},
        "published_at": now if published else None,
    }
    defaults.update(overrides)
    created = EnvHubVersion.objects.create(**defaults)
    if set_latest:
        entry.latest_version = created
        entry.save(update_fields=["latest_version"])
    if deleted:
        EnvHubVersion.all_objects.filter(pk=created.pk).update(deleted=True)
        created.refresh_from_db()
    return created


def _create_release_pair(
    *,
    env_name: str,
    suite_name: str,
    env_digest: str,
    suite_digest: str,
    env_manifest: dict[str, Any] | None = None,
    suite_manifest: dict[str, Any] | None = None,
    suite_splits: dict[str, Any] | None = None,
    suite_personas: list[Any] | None = None,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease]:
    environment_release = HarnessEnvironmentRelease.objects.create(
        organization=None,
        workspace=None,
        digest=env_digest,
        name=env_name,
        object_key=f"harness-releases/env/{env_name}.tar.gz",
        manifest=env_manifest if env_manifest is not None else {"name": env_name},
    )
    suite_release = HarnessSuiteRelease.objects.create(
        organization=None,
        workspace=None,
        digest=suite_digest,
        name=suite_name,
        environment=environment_release,
        object_key=f"harness-releases/suite/{suite_name}.tar.gz",
        manifest=suite_manifest if suite_manifest is not None else {"name": suite_name},
        splits=suite_splits,
        personas=suite_personas if suite_personas is not None else [],
    )
    return environment_release, suite_release


def _collect_all_keys(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            found.add(str(key))
            found.update(_collect_all_keys(value))
    elif isinstance(node, list):
        for item in node:
            found.update(_collect_all_keys(item))
    return found


def _assert_no_db_writes(queries: list[dict[str, str]]) -> None:
    write_prefixes = ("INSERT", "UPDATE", "DELETE")
    for query in queries:
        sql = query["sql"].lstrip().upper()
        assert not sql.startswith(write_prefixes), (
            f"Unexpected write query: {query['sql']}"
        )


# --- 1. Schema file integrity ---------------------------------------------------------------


def test_in_repo_catalog_schema_is_valid_draft_2020_12():
    assert CATALOG_SCHEMA_PATH.is_file()
    schema = load_catalog_schema()
    assert schema["$id"] == CATALOG_SCHEMA_ID
    assert schema["properties"]["schema"]["const"] == CATALOG_SCHEMA_ID
    Draft202012Validator.check_schema(schema)


# --- 2. public_versions() and selector edge cases -------------------------------------------


def test_public_versions_filters_every_visibility_status_publisher_and_publish_edge_case(
    organization,
):
    active_publisher = _create_publisher(organization, handle="futureagi")
    suspended_publisher = _create_publisher(
        organization,
        handle="suspended-pub",
        tier=Publisher.Tier.COMMUNITY,
        suspended_at=timezone.now(),
    )
    erased_publisher = _create_publisher(
        organization,
        handle="erased-pub",
        tier=Publisher.Tier.COMMUNITY,
        erased_at=timezone.now(),
    )
    deleted_publisher = _create_publisher(
        organization,
        handle="deleted-pub",
        tier=Publisher.Tier.COMMUNITY,
        deleted=True,
    )

    visible_entry = _create_entry(active_publisher, name="retail-live")
    visible_version = _create_version(visible_entry, version="1.0.0")

    yanked_version = _create_version(
        visible_entry,
        version="0.9.0",
        semver_key="000000.000009.000000",
        set_latest=False,
        yanked_at=timezone.now(),
        yanked_reason="superseded",
    )

    # Unpublished version on otherwise public listed entry
    _create_version(
        visible_entry,
        version="1.1.0",
        semver_key="000001.000001.000000",
        set_latest=False,
        published=False,
    )

    # Soft-deleted version on otherwise public listed entry
    _create_version(
        visible_entry,
        version="0.8.0",
        semver_key="000000.000008.000000",
        set_latest=False,
        deleted=True,
    )

    # Private entry
    private_entry = _create_entry(
        active_publisher,
        name="retail-private",
        visibility=EnvHubEntry.Visibility.PRIVATE,
        owner_org=organization,
    )
    _create_version(private_entry)

    # Non-listed public entries
    for bad_status in (
        EnvHubEntry.Status.UNLISTED,
        EnvHubEntry.Status.QUARANTINED,
        EnvHubEntry.Status.REMOVED,
    ):
        non_listed_entry = _create_entry(
            active_publisher,
            name=f"retail-{bad_status}",
            status=bad_status,
        )
        _create_version(non_listed_entry)

    # Soft-deleted public entry
    deleted_entry = _create_entry(active_publisher, name="retail-deleted", deleted=True)
    _create_version(deleted_entry)

    # Suspended, erased, and soft-deleted publishers
    for bad_publisher, slug in (
        (suspended_publisher, "from-suspended"),
        (erased_publisher, "from-erased"),
        (deleted_publisher, "from-deleted-pub"),
    ):
        bad_entry = _create_entry(bad_publisher, name=slug)
        _create_version(bad_entry)

    with CaptureQueriesContext(connection) as query_log:
        all_public_ids = set(public_versions().values_list("pk", flat=True))
        latest_public_ids = set(public_latest_versions().values_list("pk", flat=True))
        resolved_latest = public_version_for_ref("futureagi", "retail-live")
        resolved_pinned = public_version_for_ref(
            "futureagi", "retail-live", version="0.9.0"
        )
        resolved_unpublished = public_version_for_ref(
            "futureagi", "retail-live", version="1.1.0"
        )
        resolved_private = public_version_for_ref("futureagi", "retail-private")
        resolved_unlisted = public_version_for_ref("futureagi", "retail-unlisted")
        resolved_quarantined = public_version_for_ref("futureagi", "retail-quarantined")
        resolved_removed = public_version_for_ref("futureagi", "retail-removed")
        resolved_suspended = public_version_for_ref("suspended-pub", "from-suspended")
        resolved_erased = public_version_for_ref("erased-pub", "from-erased")
        ref_versions = list(public_versions_for_ref("futureagi", "retail-live"))

    _assert_no_db_writes(query_log.captured_queries)

    assert all_public_ids == {visible_version.pk, yanked_version.pk}
    assert latest_public_ids == {visible_version.pk}
    assert resolved_latest is not None and resolved_latest.pk == visible_version.pk
    assert resolved_pinned is not None and resolved_pinned.pk == yanked_version.pk
    assert resolved_unpublished is None
    assert resolved_private is None
    assert resolved_unlisted is None
    assert resolved_quarantined is None
    assert resolved_removed is None
    assert resolved_suspended is None
    assert resolved_erased is None
    assert [row.version for row in ref_versions] == ["1.0.0", "0.9.0"]


def test_public_notice_entry_returns_only_public_quarantined_or_removed(organization):
    publisher = _create_publisher(
        organization, handle="acme", tier=Publisher.Tier.COMMUNITY
    )
    suspended_publisher = _create_publisher(
        organization,
        handle="acme-suspended",
        tier=Publisher.Tier.COMMUNITY,
        suspended_at=timezone.now(),
    )

    listed_entry = _create_entry(
        publisher, name="live-env", status=EnvHubEntry.Status.LISTED
    )
    unlisted_entry = _create_entry(
        publisher, name="unlisted-env", status=EnvHubEntry.Status.UNLISTED
    )
    quarantined_entry = _create_entry(
        publisher, name="quar-env", status=EnvHubEntry.Status.QUARANTINED
    )
    removed_entry = _create_entry(
        publisher, name="rem-env", status=EnvHubEntry.Status.REMOVED
    )
    private_removed = _create_entry(
        publisher,
        name="priv-rem",
        visibility=EnvHubEntry.Visibility.PRIVATE,
        owner_org=organization,
        status=EnvHubEntry.Status.REMOVED,
    )
    suspended_removed = _create_entry(
        suspended_publisher,
        name="susp-rem",
        status=EnvHubEntry.Status.REMOVED,
    )

    assert public_notice_entry("acme", listed_entry.name) is None
    assert public_notice_entry("acme", unlisted_entry.name) is None
    assert public_notice_entry("acme", private_removed.name) is None
    assert public_notice_entry("acme-suspended", suspended_removed.name) is None
    assert public_notice_entry("acme", "does-not-exist") is None

    found_quarantined = public_notice_entry("acme", quarantined_entry.name)
    found_removed = public_notice_entry("acme", removed_entry.name)
    assert (
        found_quarantined is not None and found_quarantined.pk == quarantined_entry.pk
    )
    assert found_removed is not None and found_removed.pk == removed_entry.pk


# --- 3. preview.py strict validator & allowlist builder -------------------------------------


def test_preview_typed_dicts_match_e2_section_5_4():
    assert set(TaskCard.__annotations__.keys()) == TASK_CARD_KEYS
    assert set(EnvPreview.__annotations__.keys()) == PREVIEW_KEYS
    assert set(WithheldSummary.__annotations__.keys()) == WITHHELD_SUMMARY_KEYS
    assert ALLOWED_WITHHELD_KINDS == frozenset(
        {"held-out tasks", "verifier code", "reference solutions"}
    )


def test_validate_preview_accepts_valid_train_preview_and_boundary_sizes():
    max_length_card = _sample_task_card(instruction="x" * MAX_INSTRUCTION_CHARS)
    validated_card = validate_task_card(max_length_card)
    assert validated_card == max_length_card
    assert validated_card is not max_length_card

    hundred_cards = [
        _sample_task_card(id=f"train-{index:03d}") for index in range(MAX_PREVIEW_TASKS)
    ]
    validated_preview = validate_preview({"tasks": hundred_cards})
    assert len(validated_preview["tasks"]) == MAX_PREVIEW_TASKS
    assert preview_json_bytes(validated_preview) <= MAX_PREVIEW_BYTES


@pytest.mark.parametrize(
    "bad_split", ["test", "validation", "eval", "held_out", "", None, 1]
)
def test_validate_preview_rejects_non_train_split(bad_split):
    with pytest.raises(PreviewValidationError):
        validate_task_card(_sample_task_card(split=bad_split))
    with pytest.raises(PreviewValidationError):
        validate_preview({"tasks": [_sample_task_card(split=bad_split)]})


def test_validate_preview_rejects_more_than_100_tasks():
    too_many = [
        _sample_task_card(id=f"train-{index:03d}")
        for index in range(MAX_PREVIEW_TASKS + 1)
    ]
    with pytest.raises(PreviewValidationError, match="100"):
        validate_preview({"tasks": too_many})


def test_validate_preview_rejects_over_256_kib_ascii_and_multibyte_utf8():
    ascii_cards = [
        _sample_task_card(id=f"train-{index:03d}", instruction="a" * 7000)
        for index in range(40)
    ]
    assert len(ascii_cards) <= MAX_PREVIEW_TASKS
    assert preview_json_bytes({"tasks": ascii_cards}) > MAX_PREVIEW_BYTES
    with pytest.raises(PreviewValidationError, match="256 KiB|bytes"):
        validate_preview({"tasks": ascii_cards})

    # 9 cards x 7500 4-byte UTF-8 chars (~270 KiB) exceeds 256 KiB despite <100 tasks & <=8000 chars.
    multibyte_cards = [
        _sample_task_card(id=f"utf8-{index:03d}", instruction="\U0001f680" * 7500)
        for index in range(9)
    ]
    assert len(multibyte_cards) <= MAX_PREVIEW_TASKS
    assert all(
        len(card["instruction"]) <= MAX_INSTRUCTION_CHARS for card in multibyte_cards
    )
    assert preview_json_bytes({"tasks": multibyte_cards}) > MAX_PREVIEW_BYTES
    with pytest.raises(PreviewValidationError, match="256 KiB|bytes"):
        validate_preview({"tasks": multibyte_cards})


def test_validate_task_card_rejects_over_8000_char_instruction():
    with pytest.raises(PreviewValidationError, match="8000"):
        validate_task_card(
            _sample_task_card(instruction="x" * (MAX_INSTRUCTION_CHARS + 1))
        )


@pytest.mark.parametrize(
    "forbidden_key",
    [
        "withheld_globs",
        "private",
        "test_task_ids",
        "held_out",
        "answer",
        "answers",
        "reference_solution",
        "verifier",
        "extra_field",
    ],
)
def test_validate_preview_rejects_unknown_and_forbidden_keys(forbidden_key):
    with pytest.raises(PreviewValidationError):
        validate_task_card(_sample_task_card(**{forbidden_key: "secret"}))
    with pytest.raises(PreviewValidationError):
        validate_preview({"tasks": [_sample_task_card()], forbidden_key: "secret"})


@pytest.mark.parametrize(
    "bad_card_override",
    [
        {"id": ""},
        {"id": "   "},
        {"id": 123},
        {"title": None},
        {"instruction": 42},
        {"category": ["billing"]},
        {"modalities": "text"},
        {"modalities": [1]},
        {"tools": "refund"},
        {"tools": [None]},
    ],
)
def test_validate_task_card_rejects_invalid_field_types(bad_card_override):
    with pytest.raises(PreviewValidationError):
        validate_task_card(_sample_task_card(**bad_card_override))


def test_validate_task_card_rejects_missing_required_keys():
    for required_key in TASK_CARD_KEYS:
        incomplete = _sample_task_card()
        del incomplete[required_key]
        with pytest.raises(PreviewValidationError):
            validate_task_card(incomplete)


def test_validate_withheld_summary_strict_validation():
    valid = validate_withheld_summary(
        {
            "test_tasks": 10,
            "kinds": [
                WithheldKind.REFERENCE_SOLUTIONS.value,
                WithheldKind.HELD_OUT_TASKS.value,
                WithheldKind.HELD_OUT_TASKS.value,
            ],
            "answer_exposure": EnvHubVersion.AnswerExposure.WITHHELD.value,
        }
    )
    assert valid == {
        "test_tasks": 10,
        "kinds": [
            WithheldKind.HELD_OUT_TASKS.value,
            WithheldKind.REFERENCE_SOLUTIONS.value,
        ],
        "answer_exposure": EnvHubVersion.AnswerExposure.WITHHELD.value,
    }

    built = build_withheld_summary(
        test_tasks=0,
        kinds=[],
        answer_exposure=EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM.value,
    )
    assert built == {
        "test_tasks": 0,
        "kinds": [],
        "answer_exposure": EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM.value,
    }

    with pytest.raises(PreviewValidationError):
        validate_withheld_summary(
            {
                "test_tasks": 5,
                "kinds": ["solution/secret.py"],
                "answer_exposure": EnvHubVersion.AnswerExposure.WITHHELD.value,
            }
        )

    with pytest.raises(PreviewValidationError):
        validate_withheld_summary(
            {
                "test_tasks": True,
                "kinds": [],
                "answer_exposure": EnvHubVersion.AnswerExposure.WITHHELD.value,
            }
        )

    with pytest.raises(PreviewValidationError):
        validate_withheld_summary(
            {
                "test_tasks": -1,
                "kinds": [],
                "answer_exposure": EnvHubVersion.AnswerExposure.WITHHELD.value,
            }
        )

    with pytest.raises(PreviewValidationError):
        validate_withheld_summary(
            {
                "test_tasks": 1,
                "kinds": [],
                "answer_exposure": "unknown_exposure",
            }
        )

    with pytest.raises(PreviewValidationError):
        validate_withheld_summary(
            {
                "test_tasks": 1,
                "kinds": [],
                "answer_exposure": EnvHubVersion.AnswerExposure.WITHHELD.value,
                "withheld_globs": ["solution/*"],
            }
        )


def test_build_preview_keeps_only_allowlisted_train_fields_within_limits():
    raw_tasks = [
        {
            **_sample_task_card(id="train-001"),
            "private": {"answer": "SHOULD_NOT_APPEAR"},
            "solution": "DROP_ME",
        },
        {
            **_sample_task_card(
                id="test-secret-001", split="test", title="Held out title"
            ),
            "answer": "TEST_SECRET_ANSWER",
        },
        {
            **_sample_task_card(id="val-secret-001", split="validation"),
        },
    ]
    preview = build_preview(raw_tasks)
    assert len(preview["tasks"]) == 1
    assert preview["tasks"][0]["id"] == "train-001"
    assert set(preview["tasks"][0].keys()) == TASK_CARD_KEYS
    dumped = json.dumps(preview)
    assert "SHOULD_NOT_APPEAR" not in dumped
    assert "TEST_SECRET_ANSWER" not in dumped
    assert "test-secret-001" not in dumped

    # Caps at MAX_PREVIEW_TASKS (100) and MAX_PREVIEW_BYTES (256 KiB).
    over_count = [_sample_task_card(id=f"train-{index:03d}") for index in range(120)]
    bounded_count = build_preview(over_count)
    assert len(bounded_count["tasks"]) == MAX_PREVIEW_TASKS

    over_bytes = [
        _sample_task_card(id=f"big-{index:03d}", instruction="a" * 7000)
        for index in range(50)
    ]
    bounded_bytes = build_preview(over_bytes)
    assert 0 < len(bounded_bytes["tasks"]) < len(over_bytes)
    assert preview_json_bytes(bounded_bytes) <= MAX_PREVIEW_BYTES


# --- 4. Serializer output validated against env-catalog.v1.schema.json ----------------------


def test_serialize_official_runnable_entry_and_full_catalog_envelope(organization):
    publisher = _create_publisher(organization, handle="futureagi")
    env_release, suite_release = _create_release_pair(
        env_name="retail",
        suite_name="retail_base",
        env_digest=ENVIRONMENT_DIGEST,
        suite_digest=SUITE_DIGEST,
        suite_manifest={
            "name": "retail_base",
            "data_source": "upstream_pinned",
        },
    )
    entry = _create_entry(
        publisher,
        name="retail",
        title="Retail customer support",
        summary="Multi-turn retail customer service over a live database.",
    )
    certified_at = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    version = _create_version(
        entry,
        environment_release=env_release,
        suite_release=suite_release,
        certified_at=certified_at,
        data_licenses=[
            {
                "scope": CatalogLicenseScope.PACKAGE.value,
                "spdx": "Apache-2.0",
                "holder": "Future AGI",
                "source_url": "https://github.com/future-agi",
                "attribution": "Copyright Future AGI. Licensed under Apache-2.0.",
            }
        ],
    )

    generated_at = datetime(2026, 12, 18, 0, 0, 0, tzinfo=UTC)
    catalog = serialize_catalog(
        [version],
        include_preview=True,
        generated_at=generated_at,
    )
    validate_catalog_document(catalog)

    assert catalog["schema"] == CATALOG_SCHEMA_ID
    assert catalog["generated_at"] == "2026-12-18T00:00:00Z"
    assert len(catalog["entries"]) == 1

    item = catalog["entries"][0]
    assert item["ref"] == "@futureagi/retail"
    assert item["handle"] == "futureagi"
    assert item["name"] == "retail"
    assert item["ors_name"] == "retail@retail_base"
    assert item["tier"] == CatalogTier.OFFICIAL.value
    assert item["group"] == CatalogGroup.ENVIRONMENTS.value
    assert item["status"] == CatalogEntryStatus.LISTED.value
    assert item["data_source"] == CatalogDataSource.FULL.value
    assert item["hosting"] == CatalogHosting.HOSTED.value
    assert item["task_count"] == 40
    assert item["upstream_task_count"] is None
    assert item["split_counts"] == {"train": 30, "test": 10}
    assert item["certification"] == {
        "status": EnvHubVersion.Certification.CERTIFIED.value,
        "certified_at": "2026-12-01T00:00:00Z",
    }
    assert item["answer_exposure"] == EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM.value
    assert item["withheld"] == {
        "test_tasks": 10,
        "kinds": [WithheldKind.HELD_OUT_TASKS.value],
    }
    assert item["digests"] == {
        "package_digest": "",
        "environment_digest": ENVIRONMENT_DIGEST,
        "suite_digest": SUITE_DIGEST,
    }
    assert item["forked_from"] is None
    assert len(item["preview"]["tasks"]) == 1
    assert item["preview"]["tasks"][0]["id"] == "train-001"
    assert item["links"] == {
        "page": "/rl-environments/@futureagi/retail/",
        "open_in_app": "https://app.futureagi.com/dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=open",
    }


@pytest.mark.parametrize(
    ("manifest_field", "manifest_value", "expected_data_source", "expected_group"),
    [
        (
            "data_source",
            "reference_tasks",
            CatalogDataSource.REFERENCE_TASKS.value,
            CatalogGroup.BENCHMARK_PREVIEW.value,
        ),
        (
            "source_mode",
            SOURCE_MODE_BUNDLED_SUITE,
            CatalogDataSource.REFERENCE_TASKS.value,
            CatalogGroup.BENCHMARK_PREVIEW.value,
        ),
        (
            "data_source",
            "upstream_pinned",
            CatalogDataSource.FULL.value,
            CatalogGroup.ENVIRONMENTS.value,
        ),
        (
            "source_mode",
            SOURCE_MODE_PINNED_ARCHIVE,
            CatalogDataSource.FULL.value,
            CatalogGroup.ENVIRONMENTS.value,
        ),
    ],
)
def test_serialize_benchmark_preview_and_data_source_mapping(
    organization,
    manifest_field,
    manifest_value,
    expected_data_source,
    expected_group,
):
    publisher = _create_publisher(organization, handle="futureagi")
    env_release, suite_release = _create_release_pair(
        env_name="sample-benchmark",
        suite_name="sample-benchmark_base",
        env_digest=BENCH_ENVIRONMENT_DIGEST,
        suite_digest=BENCH_SUITE_DIGEST,
        env_manifest={
            "name": "sample-benchmark",
            "upstream_total_tasks": 500,
            "upstream_url": "https://example.org/dataset",
        },
        suite_manifest={
            "name": "sample-benchmark_base",
            manifest_field: manifest_value,
        },
    )
    entry = _create_entry(
        publisher,
        name="sample-benchmark",
        title="Sample benchmark adapter",
        summary="Benchmark adapter entry.",
    )
    version = _create_version(
        entry,
        environment_release=env_release,
        suite_release=suite_release,
        runtime_kind="reference_runner",
        domain="coding",
        modalities=["text"],
        license_spdx="MIT",
        license_notice="Dataset by the upstream authors, licensed under CC BY 4.0.",
        data_licenses=[
            {
                "spdx": "CC-BY-4.0",
                "holder": "Upstream authors",
                "source_url": "https://example.org/dataset",
                "attribution": "Dataset by the upstream authors, CC BY 4.0.",
            }
        ],
        task_count=3,
        split_counts={"train": 3, "test": 0},
        certification_status=EnvHubVersion.Certification.NONE,
        certified_at=None,
        environment_digest=BENCH_ENVIRONMENT_DIGEST,
        suite_digest=BENCH_SUITE_DIGEST,
        preview={},
    )

    serialized = serialize_catalog_entry(version, include_preview=True)
    validate_catalog_entry(serialized)

    assert serialized["data_source"] == expected_data_source
    assert serialized["group"] == expected_group
    assert serialized["upstream_task_count"] == 500
    assert serialized["links"]["upstream"] == "https://example.org/dataset"
    assert len(serialized["licenses"]) == 2
    assert serialized["licenses"][0]["scope"] == CatalogLicenseScope.PACKAGE.value
    assert serialized["licenses"][0]["spdx"] == "MIT"
    assert serialized["licenses"][1]["scope"] == CatalogLicenseScope.DATA.value
    assert serialized["licenses"][1]["spdx"] == "CC-BY-4.0"
    assert serialized["preview"] == {"tasks": []}
    if expected_data_source == CatalogDataSource.REFERENCE_TASKS.value:
        assert serialized["ors_name"] is None
    else:
        assert serialized["ors_name"] == "sample-benchmark@sample-benchmark_base"


def test_serialize_forked_byo_and_verified_tier_entries(organization):
    official_publisher = _create_publisher(organization, handle="futureagi")
    verified_publisher = _create_publisher(
        organization,
        handle="acme-labs",
        tier=Publisher.Tier.VERIFIED,
        display_name="Acme Labs",
    )

    parent_entry = _create_entry(official_publisher, name="parent-world")
    parent_version = _create_version(
        parent_entry,
        version="1.0.0",
        package_digest=PARENT_PACKAGE_DIGEST,
    )

    fork_entry = _create_entry(verified_publisher, name="forked-world")
    fork_version = _create_version(
        fork_entry,
        version="1.2.0",
        semver_key="000001.000002.000000",
        packaging_kind=EnvHubVersion.Packaging.PYTHON_WHEEL,
        package_digest=PACKAGE_DIGEST,
        parent_version=parent_version,
        byo_only=True,
        commercial_safe=False,
        object_key="",
        certification_status=EnvHubVersion.Certification.NONE,
        certified_at=None,
        environment_digest="",
        suite_digest="",
    )

    serialized = serialize_catalog_entry(fork_version, include_preview=False)
    validate_catalog_entry(serialized)

    assert serialized["tier"] == CatalogTier.COMMUNITY.value
    assert serialized["hosting"] == CatalogHosting.BYO_ONLY.value
    assert serialized["ors_name"] is None
    assert serialized["forked_from"] == {
        "ref": "@futureagi/parent-world",
        "version": "1.0.0",
        "package_digest": PARENT_PACKAGE_DIGEST,
    }

    # Fork whose parent is private must never expose the private parent's ref or digest.
    private_parent_entry = _create_entry(
        verified_publisher,
        name="secret-parent",
        visibility=EnvHubEntry.Visibility.PRIVATE,
        owner_org=organization,
    )
    private_parent_version = _create_version(
        private_parent_entry,
        version="2.0.0",
        package_digest="sha256:" + ("9" * 64),
    )
    public_child_entry = _create_entry(verified_publisher, name="public-child")
    public_child_version = _create_version(
        public_child_entry,
        parent_version=private_parent_version,
    )
    child_serialized = serialize_catalog_entry(
        public_child_version, include_preview=False
    )
    validate_catalog_entry(child_serialized)
    assert child_serialized["forked_from"] is None
    assert "secret-parent" not in json.dumps(child_serialized)


@pytest.mark.parametrize(
    "notice_status",
    [EnvHubEntry.Status.QUARANTINED, EnvHubEntry.Status.REMOVED],
)
def test_serialize_quarantined_and_removed_notice_entries_empty_content(
    organization, notice_status
):
    publisher = _create_publisher(
        organization, handle="acme", tier=Publisher.Tier.COMMUNITY, display_name="Acme"
    )
    entry = _create_entry(
        publisher,
        name="taken-down",
        status=notice_status,
        title="Sensitive Original Title",
        summary="Sensitive Original Summary",
    )
    version = _create_version(
        entry,
        version="0.1.0",
        semver_key="000000.000001.000000",
        packaging_kind=EnvHubVersion.Packaging.PYTHON_WHEEL,
        package_digest=PACKAGE_DIGEST,
        license_notice="Original notice text",
        preview={"tasks": [_sample_task_card(title="Sensitive Task Title")]},
    )

    deferred_version = (
        EnvHubVersion.no_workspace_objects.select_related("entry", "entry__publisher")
        .defer("preview", "certification_report")
        .get(pk=version.pk)
    )
    with CaptureQueriesContext(connection) as query_log:
        notice_from_version = serialize_catalog_entry(
            deferred_version, include_preview=True
        )
    assert len(query_log.captured_queries) == 0
    validate_catalog_entry(notice_from_version)

    assert notice_from_version == {
        "ref": "@acme/taken-down",
        "handle": "acme",
        "name": "taken-down",
        "ors_name": None,
        "title": "",
        "summary": "",
        "tier": CatalogTier.COMMUNITY.value,
        "group": CatalogGroup.ENVIRONMENTS.value,
        "status": notice_status.value,
        "version": "0.1.0",
        "packaging": EnvHubVersion.Packaging.PYTHON_WHEEL.value,
        "runtime": "",
        "domain": "",
        "modalities": [],
        "licenses": [],
        "notice": "",
        "hosting": CatalogHosting.HOSTED.value,
        "data_source": CatalogDataSource.FULL.value,
        "task_count": None,
        "upstream_task_count": None,
        "split_counts": {},
        "certification": {
            "status": EnvHubVersion.Certification.NONE.value,
            "certified_at": None,
        },
        "answer_exposure": EnvHubVersion.AnswerExposure.WITHHELD.value,
        "withheld": {"test_tasks": 0, "kinds": []},
        "digests": {"package_digest": "", "environment_digest": "", "suite_digest": ""},
        "forked_from": None,
        "preview": {"tasks": []},
        "eval_cards": [],
        "replays": [],
        "links": {"page": "/rl-environments/@acme/taken-down/", "open_in_app": ""},
    }

    # Notice entry with no version row still validates against env-catalog.v1.schema.json.
    versionless_entry = _create_entry(
        publisher,
        name="never-versioned",
        status=notice_status,
    )
    notice_without_version = serialize_notice_entry(versionless_entry)
    validate_catalog_entry(notice_without_version)
    assert notice_without_version["version"] == "0.0.0"
    assert notice_without_version["status"] == notice_status.value


def test_serialize_rejects_unlisted_entry(organization):
    publisher = _create_publisher(organization, handle="futureagi")
    unlisted_entry = _create_entry(
        publisher, name="hidden-env", status=EnvHubEntry.Status.UNLISTED
    )
    unlisted_version = _create_version(unlisted_entry)

    with pytest.raises(ValueError, match="unlisted"):
        serialize_catalog_entry(unlisted_version, include_preview=False)


def test_list_mode_defers_preview_and_certification_report_with_zero_extra_queries(
    organization,
):
    publisher = _create_publisher(organization, handle="futureagi")
    env_release, suite_release = _create_release_pair(
        env_name="support",
        suite_name="support_base",
        env_digest=ENVIRONMENT_DIGEST,
        suite_digest=SUITE_DIGEST,
    )
    entry = _create_entry(publisher, name="support")
    _create_version(
        entry,
        environment_release=env_release,
        suite_release=suite_release,
        certification_report={"checks": {"c1": "ok"}, "secret": "report-only-data"},
        preview={"tasks": [_sample_task_card(id="train-deferred-001")]},
    )

    with CaptureQueriesContext(connection) as list_fetch_queries:
        deferred_versions = list(public_latest_versions(include_preview=False))

    assert len(deferred_versions) == 1
    assert len(list_fetch_queries.captured_queries) == 1
    select_sql = list_fetch_queries.captured_queries[0]["sql"]
    assert '"simulate_env_hub_version"."preview"' not in select_sql
    assert '"simulate_env_hub_version"."certification_report"' not in select_sql

    with CaptureQueriesContext(connection) as serialize_queries:
        catalog = serialize_catalog(deferred_versions, include_preview=False)

    assert len(serialize_queries.captured_queries) == 0
    validate_catalog_document(catalog)
    assert catalog["entries"][0]["preview"] == {"tasks": []}

    # Explicit manual defer() path also triggers 0 queries in list mode.
    manual_deferred = list(public_versions().defer("preview", "certification_report"))
    with CaptureQueriesContext(connection) as manual_serialize_queries:
        single = serialize_catalog_entry(manual_deferred[0], include_preview=False)

    assert len(manual_serialize_queries.captured_queries) == 0
    assert single["preview"] == {"tasks": []}

    # Detail mode includes the validated preview task cards.
    detail_version = public_version_for_ref(
        "futureagi", "support", include_preview=True
    )
    assert detail_version is not None
    detail = serialize_catalog_entry(detail_version, include_preview=True)
    validate_catalog_entry(detail)
    assert [task["id"] for task in detail["preview"]["tasks"]] == ["train-deferred-001"]


def test_unsafe_upstream_urls_are_omitted_from_links(organization):
    publisher = _create_publisher(organization, handle="futureagi")
    env_release, suite_release = _create_release_pair(
        env_name="unsafe-link",
        suite_name="unsafe-link_base",
        env_digest=ENVIRONMENT_DIGEST,
        suite_digest=SUITE_DIGEST,
        env_manifest={"name": "unsafe-link", "upstream_url": "javascript:alert(1)"},
    )
    entry = _create_entry(publisher, name="unsafe-link")
    version = _create_version(
        entry,
        environment_release=env_release,
        suite_release=suite_release,
        data_licenses=[
            {
                "spdx": "CC-BY-4.0",
                "holder": "Upstream",
                "source_url": "http://insecure.example.org/data",
                "attribution": "Attribution",
            }
        ],
    )
    serialized = serialize_catalog_entry(version, include_preview=False)
    validate_catalog_entry(serialized)
    assert "upstream" not in serialized["links"]


def test_published_eval_cards_and_replays_exclude_withdrawn_and_internal_fields(
    organization, user
):
    publisher = _create_publisher(organization, handle="futureagi")
    entry = _create_entry(publisher, name="with-evidence")
    version = _create_version(entry)
    now = timezone.now()

    published_card = EnvHubEvalCard.objects.create(
        version=version,
        model_label="qwen3-8b-rl",
        mean=0.84,
        ci95_low=0.77,
        ci95_high=0.91,
        graded=30,
        planned=30,
        document={"schema_version": "futureagi.eval-card.v1"},
        published_by=user,
        published_at=now,
    )
    EnvHubEvalCard.objects.create(
        version=version,
        model_label="withdrawn-model",
        mean=0.10,
        published_by=user,
        published_at=now,
        withdrawn_at=now,
    )
    EnvHubEvalCard.objects.create(
        version=version,
        model_label="unpublished-model",
        mean=0.20,
    )

    published_replay = EnvHubReplay.objects.create(
        version=version,
        task_id="train-001",
        outcome=EnvHubReplay.Outcome.GRADING_ERROR,
        reward=None,
        document={"steps": [{"tool": "refund"}]},
        media_key="harness-releases/env-hub/private-media-key.mp4",
        published_by=user,
        published_at=now,
    )
    EnvHubReplay.objects.create(
        version=version,
        task_id="train-002",
        outcome=EnvHubReplay.Outcome.COMPLETE,
        reward=1.0,
        published_by=user,
        published_at=now,
        withdrawn_at=now,
    )

    cards = list(public_eval_cards_for_version(version))
    replays = list(public_replays_for_version(version))
    assert [card.pk for card in cards] == [published_card.pk]
    assert [replay.pk for replay in replays] == [published_replay.pk]

    serialized = serialize_catalog_entry(
        version,
        include_preview=True,
        eval_cards=cards,
        replays=replays,
    )
    validate_catalog_entry(serialized)
    assert len(serialized["eval_cards"]) == 1
    assert serialized["eval_cards"][0]["model_label"] == "qwen3-8b-rl"
    assert len(serialized["replays"]) == 1
    assert serialized["replays"][0]["reward"] is None
    assert "private-media-key.mp4" not in json.dumps(serialized)
    assert "withdrawn-model" not in json.dumps(serialized)
    assert "unpublished-model" not in json.dumps(serialized)


def test_validate_catalog_document_rejects_schema_violations(organization):
    publisher = _create_publisher(organization, handle="futureagi")
    entry = _create_entry(publisher, name="schema-check")
    version = _create_version(entry)
    catalog = serialize_catalog([version], include_preview=False)

    bad_extra_top = {**catalog, "unexpected_key": True}
    with pytest.raises(CatalogValidationError):
        validate_catalog_document(bad_extra_top)

    bad_entry = {**catalog["entries"][0], "withheld_globs": ["solution/*"]}
    with pytest.raises(CatalogValidationError):
        validate_catalog_entry(bad_entry)

    bad_datetime = {**catalog, "generated_at": "not-a-timestamp"}
    with pytest.raises(CatalogValidationError):
        validate_catalog_document(bad_datetime)

    oversized_preview_entry = {
        **catalog["entries"][0],
        "preview": {
            "tasks": [
                _sample_task_card(id=f"big-{index:03d}", instruction="a" * 7000)
                for index in range(40)
            ]
        },
    }
    with pytest.raises(CatalogValidationError, match="256 KiB"):
        validate_catalog_entry(oversized_preview_entry)
    with pytest.raises(CatalogValidationError, match="256 KiB"):
        validate_catalog_document({**catalog, "entries": [oversized_preview_entry]})


def test_test_only_entry_emits_null_ors_name(organization):
    publisher = _create_publisher(organization, handle="futureagi")
    env_release, suite_release = _create_release_pair(
        env_name="eval-only-bench",
        suite_name="eval-only-bench_base",
        env_digest=ENVIRONMENT_DIGEST,
        suite_digest=SUITE_DIGEST,
        suite_manifest={"name": "eval-only-bench_base", "test_only": True},
    )
    entry = _create_entry(publisher, name="eval-only-bench")
    version = _create_version(
        entry,
        environment_release=env_release,
        suite_release=suite_release,
        split_counts={"train": 0, "test": 115},
    )
    serialized = serialize_catalog_entry(version, include_preview=False)
    validate_catalog_entry(serialized)
    assert serialized["ors_name"] is None
    assert serialized["withheld"] == {
        "test_tasks": 115,
        "kinds": [WithheldKind.HELD_OUT_TASKS.value],
    }


# --- 5. Adversarial leak test ---------------------------------------------------------------


def test_no_withheld_glob_held_out_id_title_answer_or_secret_leaks_anywhere(
    organization,
):
    planted_canaries = [
        "CANARY_WITHHELD_GLOB_SOLUTION_771",
        "CANARY_WITHHELD_GLOB_VERIFIER_882",
        "CANARY_WITHHELD_GLOB_HELDOUT_993",
        "CANARY_HELD_OUT_TASK_ID_001",
        "CANARY_HELD_OUT_TITLE_SECRET",
        "CANARY_HELD_OUT_INSTRUCTION_TEXT",
        "CANARY_REFERENCE_ANSWER_VALUE",
        "CANARY_VERIFIER_CODE_SECRET",
        "CANARY_PERSONA_SECRET_PROMPT",
        "CANARY_CERT_REPORT_INTERNAL_TOKEN",
        "CANARY_OBJECT_KEY_PATH",
        "CANARY_LICENSE_PRIVATE_NOTE",
        ARCHIVE_SHA256,
    ]

    publisher = _create_publisher(organization, handle="futureagi")
    env_release, suite_release = _create_release_pair(
        env_name="leaky-world",
        suite_name="leaky-world_base",
        env_digest=ENVIRONMENT_DIGEST,
        suite_digest=SUITE_DIGEST,
        env_manifest={
            "name": "leaky-world",
            "withheld_globs": ["solution/CANARY_WITHHELD_GLOB_SOLUTION_771.py"],
            "private": {"answer": "CANARY_REFERENCE_ANSWER_VALUE"},
            "held_out_tasks": [
                {
                    "id": "CANARY_HELD_OUT_TASK_ID_001",
                    "title": "CANARY_HELD_OUT_TITLE_SECRET",
                    "instruction": "CANARY_HELD_OUT_INSTRUCTION_TEXT",
                }
            ],
        },
        suite_manifest={
            "name": "leaky-world_base",
            "test_task_ids": ["CANARY_HELD_OUT_TASK_ID_001"],
            "answers": {"CANARY_HELD_OUT_TASK_ID_001": "CANARY_REFERENCE_ANSWER_VALUE"},
            "verifier": "CANARY_VERIFIER_CODE_SECRET",
        },
        suite_splits={
            "train-001": "train",
            "CANARY_HELD_OUT_TASK_ID_001": "test",
        },
        suite_personas=[
            {"id": "p1", "prompt": "CANARY_PERSONA_SECRET_PROMPT"},
        ],
    )
    entry = _create_entry(
        publisher, name="leaky-world", title="Safe Title", summary="Safe summary"
    )
    version = _create_version(
        entry,
        environment_release=env_release,
        suite_release=suite_release,
        package_digest=PACKAGE_DIGEST,
        archive_sha256=ARCHIVE_SHA256,
        object_key="harness-releases/env-hub/CANARY_OBJECT_KEY_PATH.tar.gz",
        split_counts={"train": 10, "test": 5, "private_extra": 99},
        answer_exposure=EnvHubVersion.AnswerExposure.WITHHELD,
        withheld_globs=[
            "solution/CANARY_WITHHELD_GLOB_SOLUTION_771.py",
            "verifier/CANARY_WITHHELD_GLOB_VERIFIER_882.py",
            "held_out/CANARY_WITHHELD_GLOB_HELDOUT_993.json",
        ],
        data_licenses=[
            {
                "spdx": "CC-BY-4.0",
                "holder": "Public Holder",
                "source_url": "https://example.org/data",
                "attribution": "Public Attribution",
                "private_note": "CANARY_LICENSE_PRIVATE_NOTE",
            }
        ],
        certification_report={
            "internal_secret": "CANARY_CERT_REPORT_INTERNAL_TOKEN",
            "held_out_id": "CANARY_HELD_OUT_TASK_ID_001",
        },
        preview={"tasks": [_sample_task_card(id="train-safe-001")]},
    )

    list_catalog = serialize_catalog([version], include_preview=False)
    detail_catalog = serialize_catalog([version], include_preview=True)
    withheld_summary = withheld_summary_for_version(version)

    validate_catalog_document(list_catalog)
    validate_catalog_document(detail_catalog)
    validate_withheld_summary(withheld_summary)

    # Withheld kinds are classified cleanly into the closed enum without leaking any glob path.
    expected_kinds = [
        WithheldKind.HELD_OUT_TASKS.value,
        WithheldKind.VERIFIER_CODE.value,
        WithheldKind.REFERENCE_SOLUTIONS.value,
    ]
    assert list_catalog["entries"][0]["withheld"] == {
        "test_tasks": 5,
        "kinds": expected_kinds,
    }
    assert withheld_summary == {
        "test_tasks": 5,
        "kinds": expected_kinds,
        "answer_exposure": EnvHubVersion.AnswerExposure.WITHHELD.value,
    }

    forbidden_keys = {
        "withheld_globs",
        "private",
        "private_note",
        "private_extra",
        "test_task_ids",
        "held_out_tasks",
        "answer",
        "answers",
        "solution",
        "verifier",
        "certification_report",
        "object_key",
        "archive_sha256",
        "owner_org",
        "owner_workspace",
    }

    for payload in (list_catalog, detail_catalog, withheld_summary):
        serialized_text = json.dumps(payload)
        for canary in planted_canaries:
            assert canary not in serialized_text, f"Leaked canary {canary!r}"
        assert _collect_all_keys(payload).isdisjoint(forbidden_keys)


def test_corrupted_preview_in_db_fails_closed_on_detail_serialization(organization):
    publisher = _create_publisher(organization, handle="futureagi")
    entry = _create_entry(publisher, name="corrupted-preview")
    version = _create_version(
        entry,
        preview={
            "tasks": [
                _sample_task_card(
                    id="leaked-test-001",
                    split="test",
                    title="Leaked Held Out Task",
                )
            ]
        },
    )

    with pytest.raises(PreviewValidationError):
        serialize_catalog_entry(version, include_preview=True)


# --- 6. Shared data_source derivation & public_versions-gated forked_from -------------------


def test_derive_suite_data_source_and_serializer_fallbacks(organization):
    publisher = _create_publisher(organization, handle="futureagi")

    # 1. verification_mode=VERIFICATION_MODE_BUNDLED_SUITE (without data_source/source_mode)
    bundled_env, bundled_suite = _create_release_pair(
        env_name="bundled-bench",
        suite_name="bundled-bench_base",
        env_digest="sha256:" + ("10" * 32),
        suite_digest="sha256:" + ("11" * 32),
        env_manifest={"name": "bundled-bench"},
        suite_manifest={
            "name": "bundled-bench_base",
            "parity": {"verification_mode": VERIFICATION_MODE_BUNDLED_SUITE},
        },
    )
    assert (
        derive_suite_data_source(bundled_suite, bundled_env)
        == CatalogDataSource.REFERENCE_TASKS
    )
    assert derive_suite_data_source(bundled_suite) == CatalogDataSource.REFERENCE_TASKS
    bundled_entry = _create_entry(publisher, name="bundled-bench")
    bundled_version = _create_version(
        bundled_entry,
        environment_release=bundled_env,
        suite_release=bundled_suite,
    )
    bundled_serialized = serialize_catalog_entry(bundled_version, include_preview=False)
    validate_catalog_entry(bundled_serialized)
    assert bundled_serialized["data_source"] == CatalogDataSource.REFERENCE_TASKS.value
    assert bundled_serialized["group"] == CatalogGroup.BENCHMARK_PREVIEW.value
    assert bundled_serialized["ors_name"] is None

    # verification_mode on the suite's environment manifest also resolves when environment_release=None.
    env_bundled_env, env_bundled_suite = _create_release_pair(
        env_name="env-bundled-bench",
        suite_name="env-bundled-bench_base",
        env_digest="sha256:" + ("12" * 32),
        suite_digest="sha256:" + ("13" * 32),
        env_manifest={
            "name": "env-bundled-bench",
            "metadata": {"verification_mode": VERIFICATION_MODE_BUNDLED_SUITE},
        },
        suite_manifest={"name": "env-bundled-bench_base"},
    )
    assert (
        derive_suite_data_source(env_bundled_suite) == CatalogDataSource.REFERENCE_TASKS
    )
    assert manifest_sources_for_releases(env_bundled_suite, env_bundled_env) == (
        env_bundled_suite.manifest,
        env_bundled_env.manifest,
        env_bundled_env.manifest["metadata"],
    )

    # 2. is_public_benchmark_suite (without source_mode or verification_mode)
    public_bench_env, public_bench_suite = _create_release_pair(
        env_name="public-bench",
        suite_name="public-bench_base",
        env_digest="sha256:" + ("20" * 32),
        suite_digest="sha256:" + ("21" * 32),
        env_manifest={"name": "public-bench", "source": "public_benchmark"},
        suite_manifest={"name": "public-bench_base"},
    )
    assert (
        derive_suite_data_source(public_bench_suite, public_bench_env)
        == CatalogDataSource.REFERENCE_TASKS
    )
    public_bench_entry = _create_entry(publisher, name="public-bench")
    public_bench_version = _create_version(
        public_bench_entry,
        environment_release=public_bench_env,
        suite_release=public_bench_suite,
    )
    public_bench_serialized = serialize_catalog_entry(
        public_bench_version, include_preview=False
    )
    validate_catalog_entry(public_bench_serialized)
    assert (
        public_bench_serialized["data_source"]
        == CatalogDataSource.REFERENCE_TASKS.value
    )
    assert public_bench_serialized["group"] == CatalogGroup.BENCHMARK_PREVIEW.value
    assert public_bench_serialized["ors_name"] is None

    # 3. Missing / unsealed suite_release=None fails safe to reference_tasks / benchmark_preview.
    assert derive_suite_data_source(None) is None
    assert derive_suite_data_source(None, bundled_env) is None
    unsealed_entry = _create_entry(publisher, name="unsealed-bench")
    unsealed_version = _create_version(
        unsealed_entry,
        environment_release=None,
        suite_release=None,
        environment_digest="",
        suite_digest="",
        certification_status=EnvHubVersion.Certification.NONE,
        certified_at=None,
    )
    unsealed_serialized = serialize_catalog_entry(
        unsealed_version, include_preview=False
    )
    validate_catalog_entry(unsealed_serialized)
    assert unsealed_serialized["data_source"] == CatalogDataSource.REFERENCE_TASKS.value
    assert unsealed_serialized["group"] == CatalogGroup.BENCHMARK_PREVIEW.value
    assert unsealed_serialized["ors_name"] is None

    # 4. Soft-deleted suite_release returns None and fails safe to reference_tasks / benchmark_preview.
    deleted_env, deleted_suite = _create_release_pair(
        env_name="deleted-world",
        suite_name="deleted-world_base",
        env_digest="sha256:" + ("30" * 32),
        suite_digest="sha256:" + ("31" * 32),
        suite_manifest={"name": "deleted-world_base", "data_source": "upstream_pinned"},
    )
    HarnessSuiteRelease.all_objects.filter(pk=deleted_suite.pk).update(deleted=True)
    deleted_suite.refresh_from_db()
    assert derive_suite_data_source(deleted_suite, deleted_env) is None
    assert manifest_sources_for_releases(deleted_suite, deleted_env) == (
        deleted_env.manifest,
    )
    deleted_suite_entry = _create_entry(publisher, name="deleted-suite-world")
    deleted_suite_version = _create_version(
        deleted_suite_entry,
        environment_release=deleted_env,
        suite_release=deleted_suite,
    )
    deleted_suite_serialized = serialize_catalog_entry(
        deleted_suite_version, include_preview=False
    )
    validate_catalog_entry(deleted_suite_serialized)
    assert (
        deleted_suite_serialized["data_source"]
        == CatalogDataSource.REFERENCE_TASKS.value
    )
    assert deleted_suite_serialized["group"] == CatalogGroup.BENCHMARK_PREVIEW.value
    assert deleted_suite_serialized["ors_name"] is None

    # 5. Unrecognized explicit source_mode returns None and never defaults to full / environments.
    unknown_env, unknown_suite = _create_release_pair(
        env_name="unknown-mode",
        suite_name="unknown-mode_base",
        env_digest="sha256:" + ("40" * 32),
        suite_digest="sha256:" + ("41" * 32),
        suite_manifest={
            "name": "unknown-mode_base",
            "source_mode": "unrecognized_future_mode",
        },
    )
    assert derive_suite_data_source(unknown_suite, unknown_env) is None
    unknown_entry = _create_entry(publisher, name="unknown-mode")
    unknown_version = _create_version(
        unknown_entry,
        environment_release=unknown_env,
        suite_release=unknown_suite,
    )
    unknown_serialized = serialize_catalog_entry(unknown_version, include_preview=False)
    validate_catalog_entry(unknown_serialized)
    assert unknown_serialized["data_source"] == CatalogDataSource.REFERENCE_TASKS.value
    assert unknown_serialized["group"] == CatalogGroup.BENCHMARK_PREVIEW.value
    assert unknown_serialized["ors_name"] is None

    # 6. Non-benchmark sealed suite derives full / environments and keeps its ors_name.
    sealed_env, sealed_suite = _create_release_pair(
        env_name="ready-world",
        suite_name="ready-world_base",
        env_digest="sha256:" + ("50" * 32),
        suite_digest="sha256:" + ("51" * 32),
        env_manifest={"name": "ready-world"},
        suite_manifest={"name": "ready-world_base"},
    )
    assert derive_suite_data_source(sealed_suite, sealed_env) == CatalogDataSource.FULL
    assert derive_suite_data_source(sealed_suite) == CatalogDataSource.FULL
    sealed_entry = _create_entry(publisher, name="ready-world")
    sealed_version = _create_version(
        sealed_entry,
        environment_release=sealed_env,
        suite_release=sealed_suite,
    )
    sealed_serialized = serialize_catalog_entry(sealed_version, include_preview=False)
    validate_catalog_entry(sealed_serialized)
    assert sealed_serialized["data_source"] == CatalogDataSource.FULL.value
    assert sealed_serialized["group"] == CatalogGroup.ENVIRONMENTS.value
    assert sealed_serialized["ors_name"] == "ready-world@ready-world_base"


def test_forked_from_and_is_public_version_require_public_versions_rule(organization):
    assert is_public_version(None) is False

    active_publisher = _create_publisher(organization, handle="futureagi")
    community_publisher = _create_publisher(
        organization,
        handle="fork-author",
        tier=Publisher.Tier.COMMUNITY,
        display_name="Fork Author",
    )
    suspended_publisher = _create_publisher(
        organization,
        handle="suspended-parent-pub",
        tier=Publisher.Tier.COMMUNITY,
        suspended_at=timezone.now(),
    )
    erased_publisher = _create_publisher(
        organization,
        handle="erased-parent-pub",
        tier=Publisher.Tier.COMMUNITY,
        erased_at=timezone.now(),
    )
    deleted_publisher = _create_publisher(
        organization,
        handle="deleted-parent-pub",
        tier=Publisher.Tier.COMMUNITY,
        deleted=True,
    )

    visible_parent_entry = _create_entry(active_publisher, name="visible-parent")
    visible_parent = _create_version(
        visible_parent_entry,
        version="1.0.0",
        package_digest=PARENT_PACKAGE_DIGEST,
    )
    assert is_public_version(visible_parent) is True
    assert public_versions().filter(pk=visible_parent.pk).exists() is True

    hidden_parents: list[tuple[str, EnvHubVersion, str, str]] = []

    def _register_hidden_parent(
        label: str,
        parent_version: EnvHubVersion,
        secret_name: str,
        secret_digest: str,
    ) -> None:
        hidden_parents.append((label, parent_version, secret_name, secret_digest))

    unlisted_digest = "sha256:" + ("a1" * 32)
    unlisted_parent = _create_version(
        _create_entry(
            active_publisher,
            name="hidden-unlisted-parent",
            status=EnvHubEntry.Status.UNLISTED,
        ),
        package_digest=unlisted_digest,
    )
    _register_hidden_parent(
        "unlisted", unlisted_parent, "hidden-unlisted-parent", unlisted_digest
    )

    unpublished_digest = "sha256:" + ("a2" * 32)
    unpublished_parent = _create_version(
        _create_entry(active_publisher, name="hidden-unpublished-parent"),
        published=False,
        package_digest=unpublished_digest,
    )
    _register_hidden_parent(
        "unpublished",
        unpublished_parent,
        "hidden-unpublished-parent",
        unpublished_digest,
    )

    quarantined_digest = "sha256:" + ("a3" * 32)
    quarantined_parent = _create_version(
        _create_entry(
            active_publisher,
            name="hidden-quarantined-parent",
            status=EnvHubEntry.Status.QUARANTINED,
        ),
        package_digest=quarantined_digest,
    )
    _register_hidden_parent(
        "quarantined",
        quarantined_parent,
        "hidden-quarantined-parent",
        quarantined_digest,
    )

    removed_digest = "sha256:" + ("a4" * 32)
    removed_parent = _create_version(
        _create_entry(
            active_publisher,
            name="hidden-removed-parent",
            status=EnvHubEntry.Status.REMOVED,
        ),
        package_digest=removed_digest,
    )
    _register_hidden_parent(
        "removed", removed_parent, "hidden-removed-parent", removed_digest
    )

    suspended_digest = "sha256:" + ("a5" * 32)
    suspended_parent = _create_version(
        _create_entry(suspended_publisher, name="hidden-suspended-parent"),
        package_digest=suspended_digest,
    )
    _register_hidden_parent(
        "suspended-publisher",
        suspended_parent,
        "hidden-suspended-parent",
        suspended_digest,
    )

    erased_digest = "sha256:" + ("a6" * 32)
    erased_parent = _create_version(
        _create_entry(erased_publisher, name="hidden-erased-parent"),
        package_digest=erased_digest,
    )
    _register_hidden_parent(
        "erased-publisher", erased_parent, "hidden-erased-parent", erased_digest
    )

    deleted_version_digest = "sha256:" + ("a7" * 32)
    deleted_version_parent = _create_version(
        _create_entry(active_publisher, name="hidden-deleted-version-parent"),
        deleted=True,
        package_digest=deleted_version_digest,
    )
    _register_hidden_parent(
        "deleted-version",
        deleted_version_parent,
        "hidden-deleted-version-parent",
        deleted_version_digest,
    )

    deleted_entry_digest = "sha256:" + ("a8" * 32)
    deleted_entry_parent = _create_version(
        _create_entry(
            active_publisher, name="hidden-deleted-entry-parent", deleted=True
        ),
        package_digest=deleted_entry_digest,
    )
    _register_hidden_parent(
        "deleted-entry",
        deleted_entry_parent,
        "hidden-deleted-entry-parent",
        deleted_entry_digest,
    )

    deleted_publisher_digest = "sha256:" + ("a9" * 32)
    deleted_publisher_parent = _create_version(
        _create_entry(deleted_publisher, name="hidden-deleted-pub-parent"),
        package_digest=deleted_publisher_digest,
    )
    _register_hidden_parent(
        "deleted-publisher",
        deleted_publisher_parent,
        "hidden-deleted-pub-parent",
        deleted_publisher_digest,
    )

    for label, parent_version, secret_name, secret_digest in hidden_parents:
        assert is_public_version(parent_version) is False, label
        assert public_versions().filter(pk=parent_version.pk).exists() is False, label

        child_entry = _create_entry(community_publisher, name=f"child-of-{label}")
        child_version = _create_version(
            child_entry,
            parent_version=parent_version,
        )
        serialized = serialize_catalog_entry(child_version, include_preview=False)
        validate_catalog_entry(serialized)
        assert serialized["forked_from"] is None, label
        dumped = json.dumps(serialized)
        assert secret_name not in dumped, label
        assert secret_digest not in dumped, label


def test_serialize_catalog_list_with_mixed_forked_parents_executes_zero_queries(
    organization,
):
    official_publisher = _create_publisher(organization, handle="futureagi")
    community_publisher = _create_publisher(
        organization,
        handle="community-forks",
        tier=Publisher.Tier.COMMUNITY,
        display_name="Community Forks",
    )
    suspended_publisher = _create_publisher(
        organization,
        handle="suspended-owner",
        tier=Publisher.Tier.COMMUNITY,
        suspended_at=timezone.now(),
    )
    erased_publisher = _create_publisher(
        organization,
        handle="erased-owner",
        tier=Publisher.Tier.COMMUNITY,
        erased_at=timezone.now(),
    )

    parent_env, parent_suite = _create_release_pair(
        env_name="public-base",
        suite_name="public-base_suite",
        env_digest="sha256:" + ("60" * 32),
        suite_digest="sha256:" + ("61" * 32),
    )
    visible_parent = _create_version(
        _create_entry(official_publisher, name="public-base"),
        version="2.0.0",
        package_digest=PARENT_PACKAGE_DIGEST,
        environment_release=parent_env,
        suite_release=parent_suite,
    )

    unlisted_digest = "sha256:" + ("b1" * 32)
    unlisted_parent = _create_version(
        _create_entry(
            official_publisher,
            name="secret-unlisted-parent",
            status=EnvHubEntry.Status.UNLISTED,
        ),
        package_digest=unlisted_digest,
    )

    unpublished_digest = "sha256:" + ("b2" * 32)
    unpublished_parent = _create_version(
        _create_entry(official_publisher, name="secret-unpublished-parent"),
        published=False,
        package_digest=unpublished_digest,
    )

    suspended_digest = "sha256:" + ("b3" * 32)
    suspended_parent = _create_version(
        _create_entry(suspended_publisher, name="secret-suspended-parent"),
        package_digest=suspended_digest,
    )

    erased_digest = "sha256:" + ("b4" * 32)
    erased_parent = _create_version(
        _create_entry(erased_publisher, name="secret-erased-parent"),
        package_digest=erased_digest,
    )

    deleted_version_digest = "sha256:" + ("b5" * 32)
    deleted_version_parent = _create_version(
        _create_entry(official_publisher, name="secret-deleted-parent"),
        deleted=True,
        package_digest=deleted_version_digest,
    )

    fork_env, fork_suite = _create_release_pair(
        env_name="fork-bench",
        suite_name="fork-bench_base",
        env_digest="sha256:" + ("62" * 32),
        suite_digest="sha256:" + ("63" * 32),
        env_manifest={"name": "fork-bench", "source": "public_benchmark"},
        suite_manifest={"name": "fork-bench_base"},
    )

    _create_version(
        _create_entry(community_publisher, name="fork-visible"),
        parent_version=visible_parent,
        environment_release=parent_env,
        suite_release=parent_suite,
    )
    _create_version(
        _create_entry(community_publisher, name="fork-from-unlisted"),
        parent_version=unlisted_parent,
        environment_release=fork_env,
        suite_release=fork_suite,
    )
    _create_version(
        _create_entry(community_publisher, name="fork-from-unpublished"),
        parent_version=unpublished_parent,
        environment_release=None,
        suite_release=None,
        environment_digest="",
        suite_digest="",
        certification_status=EnvHubVersion.Certification.NONE,
        certified_at=None,
    )
    _create_version(
        _create_entry(community_publisher, name="fork-from-suspended"),
        parent_version=suspended_parent,
    )
    _create_version(
        _create_entry(community_publisher, name="fork-from-erased"),
        parent_version=erased_parent,
    )
    _create_version(
        _create_entry(community_publisher, name="fork-from-deleted"),
        parent_version=deleted_version_parent,
    )

    with CaptureQueriesContext(connection) as fetch_queries:
        versions = list(public_latest_versions(include_preview=False))

    assert len(fetch_queries.captured_queries) == 1
    assert len(versions) == 7

    with CaptureQueriesContext(connection) as serialize_queries:
        catalog = serialize_catalog(versions, include_preview=False)

    assert len(serialize_queries.captured_queries) == 0
    validate_catalog_document(catalog)

    entries_by_name = {item["name"]: item for item in catalog["entries"]}
    assert entries_by_name["fork-visible"]["forked_from"] == {
        "ref": "@futureagi/public-base",
        "version": "2.0.0",
        "package_digest": PARENT_PACKAGE_DIGEST,
    }
    assert (
        entries_by_name["fork-visible"]["data_source"] == CatalogDataSource.FULL.value
    )
    assert (
        entries_by_name["fork-from-unlisted"]["data_source"]
        == CatalogDataSource.REFERENCE_TASKS.value
    )
    assert (
        entries_by_name["fork-from-unpublished"]["data_source"]
        == CatalogDataSource.REFERENCE_TASKS.value
    )

    for hidden_child_name in (
        "fork-from-unlisted",
        "fork-from-unpublished",
        "fork-from-suspended",
        "fork-from-erased",
        "fork-from-deleted",
    ):
        assert entries_by_name[hidden_child_name]["forked_from"] is None

    serialized_json = json.dumps(catalog)
    for secret in (
        "secret-unlisted-parent",
        "secret-unpublished-parent",
        "secret-suspended-parent",
        "secret-erased-parent",
        "secret-deleted-parent",
        unlisted_digest,
        unpublished_digest,
        suspended_digest,
        erased_digest,
        deleted_version_digest,
    ):
        assert secret not in serialized_json
