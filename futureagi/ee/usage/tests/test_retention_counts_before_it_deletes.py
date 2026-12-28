"""The nightly retention jobs delete nothing for good until a person turns that on.

The jobs came with an update, and what they delete does not come back. While
``RETENTION_DELETES_DATA`` is not set they count what they would delete, log it, and
leave every row, spend total, recording and hidden row as it is.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection
from django.db.models import Q
from django.db.models.expressions import RawSQL
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from agentcc.models import (
    AgentccRequestLog,
    AgentccRequestOutcome,
    AgentccSpendLedger,
)
from agentcc.services import retention as gw_retention
from agentcc.services.log_ingestion import _retention_cutoff
from ee.usage.models.custom_billing import (
    ContractStatusChoices,
    OrganizationBillingContract,
)
from ee.usage.models.usage import PlanEntitlement
from ee.usage.services import data_retention_enforcement as dre
from ee.usage.services import retention_policy as rp
from ee.usage.tests.test_retention_needs_a_known_plan import (
    AGES,
    _ages_left,
    _company,
    _enter_days,
    _night,
    billing,  # noqa: F401 - a fixture
)
from tfc import retention_switch
from tfc.retention_switch import Expired
from tfc.temporal.schedules import agentcc_retention, data_retention
from tracer.services import analysis_retention

pytestmark = pytest.mark.django_db

ALL = (list(AGES),) * 2
# 365 days are kept, and AGES are 20, 200 and 400 days.
PAST = 400


@pytest.fixture
def cloud():
    installed = apps.is_installed
    with patch.object(
        apps,
        "is_installed",
        side_effect=lambda name: name == "ee.cloud.control_plane" or installed(name),
    ):
        yield


@pytest.fixture
def own_server():
    """Also where the private part of Cloud lies beside this one."""
    installed = apps.is_installed
    with patch.object(
        apps,
        "is_installed",
        side_effect=lambda name: name != "ee.cloud.control_plane" and installed(name),
    ):
        yield


@pytest.fixture
def without_the_job_of_cloud():
    """Its days come from the plan of every company, and these tests have none."""
    from ee.usage.tasks import retention as cloud_job

    with patch.object(cloud_job, "days_by_org", lambda *_asked: {}, create=True):
        yield


@pytest.fixture
def counted():
    """What the jobs log in place of a deletion, by kind of data."""
    with patch.object(retention_switch, "logger") as logger:
        yield lambda: {
            call.kwargs["data"]: {
                k: v for k, v in call.kwargs.items() if k not in ("data", "org_id")
            }
            for call in logger.info.call_args_list
        }


def _with_more(company):
    """Costs, an outcome, logs that are hidden from the customer already, and saved days
    that hold on Cloud, too."""
    org = company[0]
    now = timezone.now()
    rp.OrganizationRetentionPolicy.objects.filter(organization=org).update(
        days_saved_at=now
    )
    AgentccRequestLog._base_manager.filter(organization=org).update(
        cost="0.25", api_key_id="key-1", model="a-model"
    )
    for age in (20, PAST):
        AgentccRequestOutcome.objects.create(
            organization=org,
            request_id=f"req-{age}",
            event_id=f"event-{org.pk}-{age}",
            occurred_at=now - timedelta(days=age),
        )
    for age in (30, 500):
        AgentccRequestLog.no_workspace_objects.create(
            organization=org,
            request_id=f"hidden-{age}",
            started_at=now - timedelta(days=age),
            deleted=True,
        )
    return company


def _others_left(company) -> tuple[list[int], list[int]]:
    """The ages of the eval results and recordings that are still there."""
    _org, evals, calls = company
    for row in (*evals.values(), *calls.values()):
        row.refresh_from_db()
    return (
        [age for age, row in evals.items() if not row.deleted],
        [age for age, call in calls.items() if call.recording_url],
    )


def _logs(org) -> list[str]:
    return sorted(
        AgentccRequestLog._base_manager.filter(organization=org).values_list(
            "request_id", flat=True
        )
    )


@pytest.mark.parametrize("switch", [None, False], ids=["not set", "off"])
def test_the_first_nights_on_cloud_count_and_delete_nothing(
    billing,  # noqa: F811
    cloud,
    counted,
    settings,
    switch,
):
    settings.RETENTION_DELETES_DATA = switch
    company = _with_more(_company("first night"))
    org = company[0]
    _enter_days(org, 100)  # a customer of Cloud types them
    before = _logs(org)

    for _ in range(2):
        with patch.object(gw_retention, "_purge") as purge:
            failed = _night()
            assert failed == (False, False, [])
            purge.assert_not_called()

    assert _logs(org) == before
    assert _others_left(company) == ALL
    assert AgentccRequestOutcome._base_manager.filter(organization=org).count() == 2
    assert not AgentccSpendLedger._base_manager.filter(organization=org).exists()
    oldest = (timezone.now() - timedelta(days=PAST)).date().isoformat()
    found = {
        data: (row["days"], row["rows"], row["oldest"][:10], row["already_hidden"])
        for data, row in counted().items()
    }
    assert found == {
        "gateway_logs": (100, 2, oldest, 1),
        "gateway_outcomes": (100, 1, oldest, 0),
        "eval_results": (365, 1, oldest, 0),
        # The call and its snapshot.
        "simulation_recordings": (365, 2, oldest, 0),
    }


def test_what_was_counted_is_what_goes_when_it_is_turned_on(
    billing,  # noqa: F811
    cloud,
    counted,
    settings,
):
    company = _with_more(_company("then on"))
    org = company[0]
    _night()
    rows = {data: row["rows"] for data, row in counted().items()}

    settings.RETENTION_DELETES_DATA = True
    logs = gw_retention.purge_expired_request_logs()
    _night()

    assert logs == {str(org.pk): {"request_logs": rows["gateway_logs"]}}
    # No job deletes what is hidden already.
    assert _logs(org) == ["hidden-30", "hidden-500", "req-20", "req-200"]
    assert _others_left(company) == ([20, 200], [20, 200])
    ledger = AgentccSpendLedger._base_manager.get(organization=org)
    assert (ledger.request_count, float(ledger.cost)) == (1, 0.25)


@pytest.mark.parametrize(
    "switch, left", [(None, [20]), (False, list(AGES)), (True, [20])]
)
def test_on_a_server_of_ones_own_the_saved_days_delete(
    billing,  # noqa: F811
    own_server,
    counted,
    settings,
    switch,
    left,
):
    """There the people who run the server type them. Days of a plan or a row wait."""
    settings.RETENTION_DELETES_DATA = switch
    company = _company("own server")
    org = company[0]
    _enter_days(org, 100)

    _night()

    logs, evals, recordings = _ages_left(company)
    assert logs == left
    kept = [20, 200] if switch else list(AGES)
    assert (evals, recordings) == (kept, kept)
    privacy = {"retention": {"request_log_days": 100}}
    assert gw_retention.log_retention_state(org, privacy)["deletes"] is (
        switch is not False
    )


def test_shorter_days_of_a_plan_are_counted_beside_saved_ones(
    billing,  # noqa: F811
    own_server,
    counted,
):
    company = _company("both")
    org = company[0]
    _enter_days(org, 300)
    PlanEntitlement.objects.update_or_create(
        organization=org,
        plan="custom",
        feature="retention_gateway_logs_days",
        defaults={"value_int": 90},
    )

    _night()

    assert _ages_left(company)[0] == [20, 200]
    assert (counted()["gateway_logs"]["days"], counted()["gateway_logs"]["rows"]) == (
        90,
        1,
    )


def test_a_late_record_is_kept_while_nothing_is_deleted(
    billing,  # noqa: F811
    cloud,
    settings,
):
    org = _company("late record")[0]
    _enter_days(org, 100)
    late = timezone.now() - timedelta(days=PAST)

    assert not gw_retention.request_log_expired(org, late)
    assert _retention_cutoff(org) is None

    settings.RETENTION_DELETES_DATA = True
    assert gw_retention.request_log_expired(org, late)
    assert _retention_cutoff(org) is not None


def test_the_page_of_cloud_says_what_the_customer_sees(
    billing, cloud, settings  # noqa: F811
):
    """Cloud does not claim logs are hidden until the deletion switch is on."""
    settings.RETENTION_DELETES_DATA = None
    org = _company("page")[0]
    _enter_days(org, 100)
    privacy = {"retention": {"request_log_days": 100}}

    assert gw_retention.log_retention_state(org, privacy)["deletes"] is False


def _report(*args) -> str:
    out = StringIO()
    with CaptureQueriesContext(connection) as queries:
        call_command("retention_report", *args, stdout=out)
    written = [
        q["sql"]
        for q in queries.captured_queries
        if q["sql"].split(None, 1)[0].upper() in ("INSERT", "UPDATE", "DELETE")
    ]
    assert written == []
    return out.getvalue()


@pytest.mark.parametrize("switch", [None, True])
def test_one_command_shows_it_and_changes_nothing(
    billing,  # noqa: F811
    cloud,
    without_the_job_of_cloud,
    settings,
    switch,
):
    settings.RETENTION_DELETES_DATA = switch
    company = _with_more(_company("report"))
    unread = _company("unread")
    billing.add(str(unread[0].pk))
    org_id = str(company[0].pk)
    before = _logs(company[0])

    text = _report()
    lines = [json.loads(line) for line in _report("--json").splitlines()]

    assert text.startswith(
        "This report changed nothing. It stands for the nightly jobs"
    )
    assert ("not set" if switch is None else "ON") in text.splitlines()[1]
    assert "cannot be read" in text and str(unread[0].pk) in text
    assert "keeps the names and descriptions of its categories" in text
    assert _logs(company[0]) == before
    assert _others_left(company) == ALL
    oldest = (timezone.now() - timedelta(days=PAST)).date().isoformat()
    assert {
        line["data"]: (line["days"], line["rows"], line["oldest"], line["hidden"])
        for line in lines
        if line["organization_id"] == org_id
    } == {
        "gateway_logs": (365, 1, oldest, 1),
        "gateway_outcomes": (365, 1, oldest, 0),
        "eval_results": (365, 1, oldest, 0),
        "simulation_recordings": (365, 2, oldest, 0),
    }
    assert {"organization_id": str(unread[0].pk), "unread": True} in lines


def test_the_report_goes_by_the_shorter_days_of_the_job_of_cloud(
    billing,  # noqa: F811
    cloud,
):
    """Recording audio is deleted only by a window the organization explicitly
    chose (saved OrganizationRetentionPolicy or Billing-page custom
    PlanEntitlement with USER_CHOSEN_RECORDINGS_FEATURE), never by automatic
    plan-sync custom rows or the Cloud job's shorter plan days."""
    from ee.usage.tasks import retention as cloud_job

    saved, billing_chosen, plain = (
        _company("saved"),
        _company("billing-chosen"),
        _company("plain"),
    )
    rp.OrganizationRetentionPolicy.objects.filter(
        organization__in=[billing_chosen[0], plain[0]]
    ).delete()
    # Explicit Billing-page choice (marked with USER_CHOSEN_RECORDINGS_FEATURE) counts.
    PlanEntitlement.objects.create(
        organization=billing_chosen[0],
        plan="custom",
        feature="retention_sim_recordings_days",
        value_int=30,
    )
    PlanEntitlement.objects.create(
        organization=billing_chosen[0],
        plan="custom",
        feature=rp.USER_CHOSEN_RECORDINGS_FEATURE,
        value_int=1,
    )
    # Automatic plan-sync row (plan="custom" WITHOUT user-chosen marker) MUST NOT count.
    PlanEntitlement.objects.create(
        organization=plain[0],
        plan="custom",
        feature="retention_sim_recordings_days",
        value_int=14,
    )
    days = {
        str(saved[0].pk): 90,
        str(billing_chosen[0].pk): 30,
        str(plain[0].pk): 14,
    }
    with patch.object(
        cloud_job,
        "days_by_org",
        lambda kind, _failed: days if kind == "sim_recordings" else {},
        create=True,
    ):
        lines = [json.loads(line) for line in _report("--json").splitlines()]

    found = {
        line["organization_id"]: (line["days"], line["rows"])
        for line in lines
        if line.get("data") == "simulation_recordings"
    }
    assert found == {
        str(saved[0].pk): (365, 2),
        str(billing_chosen[0].pk): (30, 4),
    }


@pytest.mark.parametrize("stream_key", ["simulation_recordings", "sim_recordings"])
def test_business_per_stream_recordings_contract_ignores_stale_90d_policy_on_public_side(
    billing,  # noqa: F811
    cloud,
    stream_key,
):
    """A Business contract agreeing 730 recording days (under either canonical
    or internal key spelling) prevents a stale 90d OrganizationRetentionPolicy
    row from deleting recordings on the public side."""
    org = _company("biz-730-rec")[0]
    rp.OrganizationRetentionPolicy.objects.filter(organization=org).delete()
    OrganizationBillingContract.objects.create(
        organization=org,
        status=ContractStatusChoices.ACTIVE,
        plan_key="business",
        contract_start_date=timezone.now().date() - timedelta(days=30),
        extra_limits={"retention_days": {stream_key: 730}},
    )
    row = rp.OrganizationRetentionPolicy.objects.create(
        organization=org,
        data_type="simulation_recordings",
        retention_days=90,
        days_saved_at=timezone.now(),
    )

    assert (
        rp.contract_retention_days(str(org.pk), "simulation_recordings") == 730
    )
    assert (
        rp.effective_chosen_policy_days(
            row, now=timezone.now(), strict=True, is_cloud=True
        )
        is None
    )
    assert (
        rp.chosen_recordings_days(str(org.pk), now=timezone.now(), is_cloud=True)
        is None
    )


def test_per_stream_recordings_contract_keeps_its_window_during_end_grace(
    billing,  # noqa: F811
):
    """A per-stream recording contract protects its days for the seven-day
    renewal window after the contract ends, then releases them."""
    org = _company("biz-recordings-end-grace")[0]
    today = timezone.now().date()
    contract = OrganizationBillingContract.objects.create(
        organization=org,
        status=ContractStatusChoices.ACTIVE,
        plan_key="business",
        contract_start_date=today - timedelta(days=30),
        contract_end_date=today - timedelta(days=1),
        extra_limits={"retention_days": {"simulation_recordings": 730}},
    )

    assert rp.contract_retention_days(str(org.pk), "simulation_recordings") == 730

    contract.contract_end_date = today - timedelta(days=8)
    contract.save(update_fields=["contract_end_date"])
    assert rp.contract_retention_days(str(org.pk), "simulation_recordings") == 0


@pytest.mark.parametrize("days", [30, 730])
def test_the_report_marks_a_line_with_fewer_days_than_the_contract_promises(
    billing,  # noqa: F811
    cloud,
    without_the_job_of_cloud,
    days,
):
    """Also when nothing is past the days yet: the next night there may be."""
    today = timezone.now().date()
    with_contract = _company("contract")[0]
    ended = _company("ended")[0]
    # Only the lines below, and no days that the companies saved themselves.
    rp.OrganizationRetentionPolicy.objects.all().delete()
    PlanEntitlement.objects.all().delete()
    for org, last_day in ((with_contract, None), (ended, today - timedelta(days=1))):
        OrganizationBillingContract.objects.create(
            organization=org,
            status=ContractStatusChoices.ACTIVE,
            plan_key="enterprise",
            contract_start_date=today - timedelta(days=90),
            contract_end_date=last_day,
            observe_retention_days=730,
        )
    lines = [
        Expired(str(org.pk), data, days, 0, None, 0)
        for org in (with_contract, ended)
        for data in ("gateway_logs", "insight_reports")
    ]
    with patch.object(gw_retention, "expired_request_logs", return_value=lines):
        text = _report()
        found = [json.loads(line) for line in _report("--json").splitlines()]

    marked = [
        (line["organization_id"], line["data"], line["contract_days"])
        for line in found
        if line.get("contract_days")
    ]
    if days == 730:
        assert marked == []
        assert "DO NOT TURN THE DELETION ON" not in text
        return
    assert marked == [
        (str(with_contract.pk), "gateway_logs", 730),
        (str(with_contract.pk), "insight_reports", 730),
    ]
    warning = text.split("DO NOT TURN THE DELETION ON")[1]
    assert str(with_contract.pk) in warning and str(ended.pk) not in warning


@pytest.mark.parametrize("where", ["row", "gateway settings"])
def test_fewer_days_that_somebody_saved_do_not_stop_the_deletion(
    billing,  # noqa: F811
    cloud,
    where,
):
    """Else one such company would hold it up for ever, or people learn to look away."""
    org = _company("own days")[0]
    OrganizationBillingContract.objects.create(
        organization=org,
        status=ContractStatusChoices.ACTIVE,
        plan_key="enterprise",
        contract_start_date=timezone.now().date() - timedelta(days=90),
        observe_retention_days=730,
    )
    data = "eval_results" if where == "row" else "gateway_logs"
    line = Expired(str(org.pk), data, 100, 3, None, 0)

    def look() -> tuple[str, bool]:
        with patch.object(gw_retention, "expired_request_logs", return_value=[line]):
            found = [json.loads(row) for row in _report("--json").splitlines()]
            shown = next(
                row
                for row in found
                if (row["organization_id"], row.get("days")) == (str(org.pk), 100)
            )
            return _report(), shown["days_are_saved"]

    text, saved = look()
    assert "DO NOT TURN THE DELETION ON" in text and not saved

    if where == "row":
        rp.OrganizationRetentionPolicy.objects.filter(
            organization=org, data_type=data
        ).update(retention_days=100, days_saved_at=timezone.now())
    else:
        _enter_days(org, 100)
    text, saved = look()
    held = text.partition("DO NOT TURN THE DELETION ON")[2].partition("\n")[0]
    assert saved and str(org.pk) not in held
    own = text.partition("fewer days are saved")[2].partition("\n")[0]
    assert str(org.pk) in own


def test_a_contract_that_cannot_be_read_is_named_and_stops_nobody_else(billing, cloud):  # noqa: F811
    company = _with_more(_company("other"))
    org_id = str(_company("contract")[0].pk)
    real = rp.days_promised_by_contract

    def promised(asked, data_type):
        if asked == org_id:
            raise LookupError("no answer")
        return real(asked, data_type)

    with patch.object(rp, "days_promised_by_contract", promised):
        lines = [json.loads(line) for line in _report("--json").splitlines()]

    assert {"organization_id": org_id, "unread": True} in lines
    assert str(company[0].pk) in {line["organization_id"] for line in lines}


def test_a_count_that_takes_too_long_is_given_up():
    org = _company("slow")[0]
    slow = Q(
        organization=org, request_id__gt=RawSQL("(SELECT '' FROM pg_sleep(1))", [])
    )

    with patch.object(retention_switch, "COUNT_LIMIT_MS", 50):
        found = retention_switch.count_expired(AgentccRequestLog, slow, "started_at")

    assert found == {"rows": None, "hidden": None, "oldest": None}
    assert AgentccRequestLog._base_manager.filter(organization=org).count() == len(AGES)


@pytest.mark.parametrize("slow", ["one statement", "many short ones"])
def test_what_was_written_about_traces_is_given_up_kind_by_kind(
    billing,  # noqa: F811
    slow,
    without_the_job_of_cloud,
):
    """A kind that was not counted must not read as nothing."""
    org_id = str(_company("slow")[0].pk)

    def reports(*_asked):
        for _ in range(100):
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_sleep(%s)", [1 if slow == "one statement" else 0.01]
                )
            yield uuid4(), None

    with (
        patch.object(retention_switch, "COUNT_LIMIT_MS", 200),
        patch.object(analysis_retention, "_insights_to_date", reports),
    ):
        lines = dre.count_expired_analysis(org_id, 30)

    assert lines == [
        Expired(org_id, data, 30, None, None, None)
        for data in analysis_retention.ANALYSIS_KINDS
    ]

    with patch.object(gw_retention, "expired_request_logs", return_value=lines):
        text = _report()
    given_up = r"AT LEAST \d+ rows would go\. 7 of \d+ counts were given up"
    assert re.search(given_up, text)
    assert all(
        f"{data} " in text and "too many to count" in text
        for data in analysis_retention.ANALYSIS_KINDS
    )


@pytest.mark.parametrize("switch", [None, True])
def test_the_summary_of_the_night_says_whether_it_only_counted(
    billing,  # noqa: F811
    cloud,
    settings,
    switch,
):
    settings.RETENTION_DELETES_DATA = switch
    _company("summary")
    with (
        patch.object(agentcc_retention, "logger") as logs,
        patch.object(data_retention, "logger") as others,
        patch(
            "ee.usage.services.data_retention_enforcement."
            "delete_managed_recording_object",
            return_value=True,
        ),
    ):
        # Without the wrapper, which closes the connection of the test.
        for activity in (
            agentcc_retention.purge_expired_agentcc_request_logs_activity,
            data_retention.enforce_org_data_retention_activity,
        ):
            getattr(activity, "_original_func", activity)()

    for logger in (logs, others):
        said = logger.info.call_args.kwargs
        assert said["only_counted"] is (switch is None)
    assert (logs.info.call_args.kwargs["rows_deleted"] == 0) is (switch is None)
