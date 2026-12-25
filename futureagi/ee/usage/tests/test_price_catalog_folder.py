"""Where the price catalog is looked for, and what happens without one."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.apps import apps
from django.test import override_settings
from rest_framework.test import APIClient

import ee.usage
from ee.usage.models.billing_ledger import UsageEventRecord, UsageEventRefusal
from ee.usage.models.usage import UsageEventLog
from ee.usage.services import rating, usage_ingest
from ee.usage.tests.ledger_support import CATALOG_DIR, v1_event, with_catalog

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh():
    rating.reset_catalog_cache()
    yield
    rating.reset_catalog_cache()


@pytest.fixture
def cloud():
    with (
        patch.object(rating, "is_cloud", return_value=True),
        override_settings(BILLING_PRICE_CATALOG_DIR=None),
    ):
        yield


def test_on_cloud_it_lies_in_the_package_beside_this_one(cloud):
    packages = Path(ee.usage.__file__).resolve().parents[1]
    assert rating.catalog_dir() == packages / "cloud" / "catalog"


@override_settings(BILLING_PRICE_CATALOG_DIR=None)
def test_off_cloud_there_is_none_to_look_for():
    with patch.object(rating, "is_cloud", return_value=False):
        assert rating.catalog_dir() is None
        assert rating.catalogs() == ()


def test_a_folder_that_is_named_counts_first(cloud, tmp_path):
    with override_settings(BILLING_PRICE_CATALOG_DIR=str(tmp_path)):
        assert rating.catalog_dir() == tmp_path


@pytest.mark.parametrize(
    ("is_cloud", "folder", "told"),
    [(True, "empty", 1), (True, "with a catalog", 0), (False, "empty", 0)],
)
def test_a_cloud_server_without_a_catalog_says_so_at_its_start(
    tmp_path, is_cloud, folder, told
):
    directory = tmp_path if folder == "empty" else CATALOG_DIR
    with (
        patch.object(rating, "is_cloud", return_value=is_cloud),
        override_settings(BILLING_PRICE_CATALOG_DIR=str(directory)),
        patch("tfc.logging.sentry.capture_message") as capture,
        patch.object(rating.logger, "error") as log,
    ):
        apps.get_app_config("usage").ready()

    names = [call.args[0] for call in log.call_args_list + capture.call_args_list]
    assert names.count("price_catalog_missing") == 2 * told


def _memory(org, workspace=None, **change):
    """Memory has no name among the products of the contract."""
    event = v1_event(
        org.pk,
        f"omega:usage:v1:{org.pk}:memory:1",
        dimension="memory_storage_gb_month",
        event_type="memory_storage_gb_month",
        product="platform",
        unit="gb_month",
        quantity="2",
        occurred_at="2026-11-30T11:00:00Z",
        system="ee_daemon",
        ref="memory:1",
        workspace_id=workspace and workspace.pk,
    )
    return event | change


@pytest.fixture
def with_memory(tmp_path):
    catalog = json.loads((CATALOG_DIR / "price-catalog.v0.json").read_text())
    row = {
        "id": "memory_storage_gb_month",
        "product": "memory",
        "native_unit": "gb_month",
        "native_to_display_divisor": 1,
        "settlement_class": {"value": "invoice"},
    }
    catalog["dimensions"].append(row)
    for event_type in (row["id"], "memory_kept_gb_month"):
        catalog["event_types"].append(
            {"event_type": event_type, "dimension": row["id"]}
        )
    (tmp_path / "price-catalog.v0.json").write_text(json.dumps(catalog))
    with with_catalog(tmp_path):
        yield tmp_path


@pytest.mark.integration
def test_platform_stands_for_a_product_the_contract_has_no_name_for(
    with_memory, organization, workspace
):
    credential, _token = usage_ingest.create_service_credential(
        "hosted",
        systems=["ee_daemon"],
        products=["platform", "sandboxes"],
        bindings=[(organization, workspace.pk)],
    )
    event = _memory(organization, workspace)

    def ingest(item):
        (result,) = usage_ingest.ingest_events(
            [item], credential=credential, received_at=NOW
        )
        return result.status, result.reason

    assert ingest(event) == ("accepted", None)
    assert ingest(event) == ("duplicate", None)
    assert UsageEventRecord.objects.get().product == "platform"
    assert ingest(event | {"product": "sandboxes"}) == ("refused", "product_mismatch")


OLD_NAME = {
    "dimension": "memory_kept_gb_month",
    "event_type": "memory_kept_gb_month",
}


@pytest.mark.integration
@pytest.mark.parametrize("first", [{}, OLD_NAME], ids=["new first", "old first"])
def test_an_event_under_two_names_of_its_dimension_is_one_event(
    with_memory, organization, workspace, first
):
    """The producer is updated while an answer to it was lost."""
    credential, _token = usage_ingest.create_service_credential(
        "hosted",
        systems=["ee_daemon"],
        products=["platform"],
        bindings=[(organization, workspace.pk)],
    )
    second = {} if first else OLD_NAME
    statuses = []
    for change in (first, second, first):
        event = _memory(organization, workspace, **change)
        foreseen = usage_ingest.check_event(
            event, credential=credential, received_at=NOW
        )
        (result,) = usage_ingest.ingest_events(
            [event], credential=credential, received_at=NOW
        )
        assert foreseen.status == result.status
        statuses.append(result.status)

    assert statuses == ["accepted", "duplicate", "duplicate"]
    record = UsageEventRecord.objects.select_related("event").get()
    names = (record.event.dimension, record.event.event_type)
    assert names == ("memory_storage_gb_month",) * 2
    assert not UsageEventRefusal.objects.exists()


@pytest.mark.integration
def test_what_the_intake_would_answer_is_told_without_a_trace(
    with_memory, organization, workspace
):
    credential, _token = usage_ingest.create_service_credential(
        "hosted",
        systems=["ee_daemon"],
        products=["platform", "sandboxes"],
        bindings=[(organization, workspace.pk)],
    )

    def told(event):
        result = usage_ingest.check_event(event, credential=credential, received_at=NOW)
        return result.status, result.reason

    event = _memory(organization, workspace)
    assert told(event) == ("accepted", None)
    assert told(event | {"product": "sandboxes"}) == ("refused", "product_mismatch")
    assert told({"not": "an event"}) == ("refused", "malformed_event")
    assert not UsageEventRecord.objects.exists()
    assert not UsageEventRefusal.objects.exists()

    usage_ingest.ingest_events([event], credential=credential, received_at=NOW)
    assert told(event) == ("duplicate", None)
    assert told(event | {"quantity": "9"}) == ("refused", "idempotency_conflict")


@pytest.mark.integration
def test_without_a_catalog_the_producer_keeps_its_events(
    with_memory, organization, workspace
):
    _credential, token = usage_ingest.create_service_credential(
        "hosted",
        systems=["ee_daemon"],
        products=["platform"],
        bindings=[(organization, workspace.pk)],
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    recent = datetime.now(UTC) - timedelta(minutes=1)
    event = _memory(
        organization, workspace, occurred_at=recent.strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    def send():
        rating.reset_catalog_cache()
        return client.post(
            "/usage/ledger/v1/events/", {"events": [event]}, format="json"
        )

    catalog = with_memory / "price-catalog.v0.json"
    text = catalog.read_text()
    for broken in ("", "{"):
        catalog.write_text(broken)
        assert send().status_code == 503
    catalog.unlink()
    assert send().status_code == 503
    assert not UsageEventRefusal.objects.exists()

    catalog.write_text(text)
    assert [r["status"] for r in send().json()["results"]] == ["accepted"]


@pytest.mark.integration
@pytest.mark.parametrize("by", ["the producer", "the summary ingest"])
def test_an_event_stored_under_an_earlier_id_is_known(
    with_memory, organization, workspace, by
):
    credential, _token = usage_ingest.create_service_credential(
        "hosted",
        systems=["ee_daemon"],
        products=["platform"],
        bindings=[(organization, workspace.pk)],
    )
    event = _memory(organization, workspace)
    name = f"fagi:v2:usage:caller:{organization.pk}:{event['event_id']}:"
    earlier = {
        "the producer": event["event_id"],
        "the summary ingest": usage_ingest.derive_event_id(name),
    }[by]
    UsageEventLog.objects.create(
        event_id=earlier,
        organization=organization,
        event_type=event["event_type"],
        dimension=event["dimension"],
        amount_raw=2,
        amount_display=2,
        period="2026-11",
        timestamp=NOW,
    )

    def statuses(item):
        (result,) = usage_ingest.ingest_events(
            [item], credential=credential, received_at=NOW
        )
        told = usage_ingest.check_event(item, credential=credential, received_at=NOW)
        return told.status, result.status

    assert statuses(event) == ("duplicate", "duplicate")
    assert statuses(event | {"quantity": "9"}) == ("refused", "refused")
    assert UsageEventLog.objects.count() == 1
