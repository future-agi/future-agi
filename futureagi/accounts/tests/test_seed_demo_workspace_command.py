"""An install's first admin, and any organization that skipped sign-up, gets the demo workspace.

Sign-up records a ``DemoSeedRequest`` for each new organization. An e2e-minted
organization (``first_signup(seed_demo_data=False)``) never does, and an
operator needs a way to give an install's first organization the demo data
when its seed was never recorded. ``manage.py seed_demo_workspace`` records
the same request the sign-up seed records, once per organization, and hands it
to the existing seeding (``seed_demo_data_activity`` and the recovery
schedule). It never seeds an organization twice.
"""

import json
import os
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import (
    CommandError,
    call_command,
    get_commands,
    load_command_class,
)
from django.db import connection
from django.utils import timezone

from accounts.models import User
from accounts.models.demo_seed import DemoSeedRequest
from accounts.models.organization_membership import OrganizationMembership
from accounts.utils import first_signup
from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS
from tfc.constants.levels import Level

COMMAND = "seed_demo_workspace"
BACKEND_ROOT = Path(__file__).resolve().parents[2]
GUARD_ENV = (
    "SERVICE_TYPE",
    "STARTUP_DB_MUTATION_MODE",
    "NO_STARTUP_DB_MUTATIONS",
    "ENV_TYPE",
    "CLOUD_DEPLOYMENT",
)
OPERATOR_JOB = {"SERVICE_TYPE": "bootstrap", "STARTUP_DB_MUTATION_MODE": "operator"}
PASSWORD = "SafePassword123!"
JSON_KEYS = {"org_id", "request_id", "status"}


@pytest.fixture(autouse=True)
def local_mutation_mode(monkeypatch):
    """The explicit local mode, as ./bin/dev manage runs a command."""
    for name in GUARD_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")


@pytest.fixture
def dispatched():
    """Seeds handed to the seeding activity; no Temporal server is reached."""
    calls = []

    def start_activity(name, *args, **kwargs):
        calls.append((name, kwargs.get("args")))

    with patch("tfc.temporal.drop_in.start_activity", side_effect=start_activity):
        yield calls


@pytest.fixture
def signup(db):
    """An account and organization made as e2e mints them: no demo seed."""
    with (
        patch("accounts.utils.is_cloud_env", return_value=False),
        patch("accounts.utils._fire_deployment_telemetry_registration"),
    ):

        def make(email):
            return first_signup(
                {"email": email, "full_name": "Install Admin", "password": PASSWORD},
                seed_demo_data=False,
            )

        yield make


def _organization(user):
    return (
        OrganizationMembership.no_workspace_objects.get(user=user, is_active=True)
    ).organization


def _run(*args, capture=None):
    out = StringIO()
    if capture is not None:
        with capture(execute=True):
            call_command(COMMAND, *args, stdout=out, stderr=StringIO())
    else:
        call_command(COMMAND, *args, stdout=out, stderr=StringIO())
    return out.getvalue()


def _json(*args, capture=None):
    return json.loads(_run(*args, "--json", capture=capture))


def _row(organization):
    request = DemoSeedRequest.objects.get(organization=organization)
    return (
        request.user_id,
        request.traces_seeded,
        request.datasets_seeded,
        request.completed_at,
        request.last_attempt_at,
    )


def test_the_command_is_an_accounts_command_on_the_operator_list():
    assert get_commands().get(COMMAND) == "accounts"
    assert COMMAND in OPERATOR_STARTUP_MUTATION_COMMANDS


def test_help_names_every_flag_and_what_it_does():
    command = load_command_class("accounts", COMMAND)
    text = " ".join(command.create_parser("manage.py", COMMAND).format_help().split())

    for flag in ("--org", "--admin-email", "--first-admin", "--wait", "--json"):
        assert flag in text
    assert "demo" in text
    assert "never seeds an organization twice" in text


def test_a_new_organization_gets_one_seed_request_and_one_dispatch(
    signup, dispatched, django_capture_on_commit_callbacks
):
    user = signup("first-admin@example.com")
    organization = _organization(user)
    assert not DemoSeedRequest.objects.filter(organization=organization).exists()

    result = _json(
        "--org", str(organization.id), capture=django_capture_on_commit_callbacks
    )

    assert result == {
        "org_id": str(organization.id),
        "request_id": str(organization.id),
        "status": "queued",
    }
    request = DemoSeedRequest.objects.get(organization=organization)
    assert request.user_id == user.id
    assert (request.traces_seeded, request.datasets_seeded) == (False, False)
    assert request.completed_at is None
    assert DemoSeedRequest.objects.count() == 1
    assert dispatched == [("seed_demo_data_activity", (str(organization.id),))]


def test_a_second_run_reports_the_request_in_flight_and_changes_nothing(
    signup, dispatched, django_capture_on_commit_callbacks
):
    organization = _organization(signup("again@example.com"))
    _run("--org", str(organization.id), capture=django_capture_on_commit_callbacks)
    before = _row(organization)

    result = _json(
        "--org", str(organization.id), capture=django_capture_on_commit_callbacks
    )
    text = _run("--org", str(organization.id))

    assert result["status"] == "in_flight"
    assert "already" in text and "in flight" in text
    assert _row(organization) == before
    assert DemoSeedRequest.objects.count() == 1
    assert len(dispatched) == 1


def test_a_completed_seed_is_not_repeated(
    signup, dispatched, django_capture_on_commit_callbacks
):
    user = signup("done@example.com")
    organization = _organization(user)
    DemoSeedRequest.objects.create(
        user=user,
        organization=organization,
        traces_seeded=True,
        datasets_seeded=True,
        completed_at=timezone.now(),
    )
    before = _row(organization)

    capture = django_capture_on_commit_callbacks
    result = _json("--org", str(organization.id), capture=capture)
    text = _run("--org", str(organization.id), capture=capture)

    assert result["status"] == "completed"
    assert "already seeded" in text and "nothing to do" in text
    assert dispatched == []
    assert _row(organization) == before


def test_a_stopped_seed_is_reported_not_restarted(
    signup, dispatched, django_capture_on_commit_callbacks
):
    user = signup("stopped@example.com")
    organization = _organization(user)
    DemoSeedRequest.objects.create(
        user=user,
        organization=organization,
        traces_seeded=True,
        datasets_seeded=False,
        completed_at=timezone.now(),
    )
    before = _row(organization)

    capture = django_capture_on_commit_callbacks
    result = _json("--org", str(organization.id), capture=capture)
    text = _run("--org", str(organization.id), capture=capture)

    assert result["status"] == "stopped"
    assert "restart_demo_seeding" in text
    assert dispatched == []
    assert _row(organization) == before


def test_admin_email_resolves_that_users_organization(
    signup, dispatched, django_capture_on_commit_callbacks
):
    signup("someone-else@example.com")
    user = signup("named-admin@example.com")
    organization = _organization(user)

    result = _json(
        "--admin-email",
        "Named-Admin@Example.com",
        capture=django_capture_on_commit_callbacks,
    )

    assert result["org_id"] == str(organization.id)
    assert DemoSeedRequest.objects.get().organization_id == organization.id
    assert DemoSeedRequest.objects.get().user_id == user.id


def test_first_admin_is_the_earliest_active_admin(
    signup, dispatched, django_capture_on_commit_callbacks
):
    inactive = signup("inactive@example.com")
    demoted = signup("demoted@example.com")
    first = signup("first@example.com")
    signup("second@example.com")
    # The earliest account is no longer active, and the next one is no longer
    # an admin of its organization. Two active admins are left; the earlier
    # of them is the install's first admin.
    User.objects.filter(pk=inactive.pk).update(is_active=False)
    OrganizationMembership.no_workspace_objects.filter(user=demoted).update(
        level=Level.MEMBER, role="Member"
    )

    result = _json("--first-admin", capture=django_capture_on_commit_callbacks)

    assert result["org_id"] == str(_organization(first).id)
    assert DemoSeedRequest.objects.get().user_id == first.id


def test_an_account_made_by_create_user_keeps_its_one_seed(
    signup, dispatched, django_capture_on_commit_callbacks
):
    # create_user and the Helm chart's first admin record the seed as sign-up
    # does, so running the command for that admin after install reports the
    # recorded seed and queues nothing more.
    from accounts.utils import create_owner_account

    with (
        patch("accounts.utils.is_cloud_env", return_value=False),
        patch("accounts.utils._fire_deployment_telemetry_registration"),
    ):
        user = create_owner_account(
            "cli-admin@example.com", "CLI Admin", PASSWORD, telemetry_source="cli"
        )
    organization = _organization(user)
    before = _row(organization)

    result = _json("--first-admin", capture=django_capture_on_commit_callbacks)

    assert result == {
        "org_id": str(organization.id),
        "request_id": str(organization.id),
        "status": "in_flight",
    }
    assert _row(organization) == before
    assert DemoSeedRequest.objects.count() == 1
    assert dispatched == []


@pytest.mark.parametrize(
    "args, reason",
    [
        (["--org", "00000000-0000-4000-8000-000000000000"], "No organization"),
        (["--admin-email", "nobody@example.com"], "No active user"),
    ],
    ids=["unknown-org", "unknown-user"],
)
def test_a_missing_organization_or_user_exits_non_zero_with_a_plain_reason(
    signup, dispatched, args, reason
):
    signup("present@example.com")

    with pytest.raises(CommandError) as refused:
        _run(*args)

    assert refused.value.returncode != 0
    assert reason in str(refused.value)
    assert "Traceback" not in str(refused.value)
    assert not DemoSeedRequest.objects.exists()
    assert dispatched == []


def test_first_admin_without_any_admin_exits_non_zero(db, dispatched):
    with pytest.raises(CommandError) as refused:
        _run("--first-admin")

    assert refused.value.returncode != 0
    assert "No active admin" in str(refused.value)
    assert not DemoSeedRequest.objects.exists()


def test_a_malformed_org_id_is_refused_with_exit_code_2(db, dispatched):
    with pytest.raises(CommandError) as refused:
        _run("--org", "not-an-organization-id")

    assert refused.value.returncode == 2
    assert "UUID" in str(refused.value)


@pytest.mark.parametrize(
    "extra, message",
    [([], "one of the arguments"), (["--first-admin"], "not allowed with")],
    ids=["none", "two"],
)
def test_exactly_one_way_to_name_the_organization(signup, dispatched, extra, message):
    organization = _organization(signup("one-way@example.com"))
    args = extra and ["--org", str(organization.id), *extra]

    with pytest.raises(CommandError, match=message):
        _run(*args)
    assert not DemoSeedRequest.objects.exists()


def test_json_prints_only_the_three_fields_and_no_secret(
    signup, dispatched, django_capture_on_commit_callbacks
):
    user = signup("json-admin@example.com")
    organization = _organization(user)

    raw = _run(
        "--admin-email",
        user.email,
        "--json",
        capture=django_capture_on_commit_callbacks,
    )

    assert set(json.loads(raw)) == JSON_KEYS
    lowered = raw.lower()
    for word in ("password", "secret", "token", "key", PASSWORD.lower()):
        assert word not in lowered
    assert user.email not in raw
    assert str(user.id) not in raw
    assert raw.strip() == json.dumps(
        {
            "org_id": str(organization.id),
            "request_id": str(organization.id),
            "status": "queued",
        }
    )


def test_wait_blocks_until_the_seed_completes(
    signup, dispatched, django_capture_on_commit_callbacks
):
    organization = _organization(signup("waits@example.com"))
    sleeps = []

    def finish_after_two_polls(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            DemoSeedRequest.objects.filter(organization=organization).update(
                traces_seeded=True, datasets_seeded=True, completed_at=timezone.now()
            )

    with patch("time.sleep", side_effect=finish_after_two_polls):
        result = _json(
            "--org",
            str(organization.id),
            "--wait",
            "30",
            capture=django_capture_on_commit_callbacks,
        )

    assert result["status"] == "completed"
    assert len(sleeps) == 2


def test_wait_reports_a_seed_that_stops_and_exits_non_zero(
    signup, dispatched, django_capture_on_commit_callbacks
):
    organization = _organization(signup("stops@example.com"))

    def stop(seconds):
        DemoSeedRequest.objects.filter(organization=organization).update(
            traces_seeded=True, completed_at=timezone.now()
        )

    out = StringIO()
    with (
        patch("time.sleep", side_effect=stop),
        django_capture_on_commit_callbacks(execute=True),
        pytest.raises(CommandError) as refused,
    ):
        call_command(
            COMMAND, "--org", str(organization.id), "--wait", "30", "--json", stdout=out
        )

    assert refused.value.returncode != 0
    assert "restart_demo_seeding" in str(refused.value)
    assert json.loads(out.getvalue())["status"] == "stopped"


def test_wait_that_runs_out_exits_non_zero_and_leaves_the_seed_queued(
    signup, dispatched, django_capture_on_commit_callbacks
):
    organization = _organization(signup("slow@example.com"))
    clock = iter(range(0, 1000, 5))

    out = StringIO()
    with (
        patch("time.sleep"),
        patch("time.monotonic", side_effect=lambda: next(clock)),
        django_capture_on_commit_callbacks(execute=True),
        pytest.raises(CommandError) as refused,
    ):
        call_command(
            COMMAND, "--org", str(organization.id), "--wait", "20", "--json", stdout=out
        )

    assert refused.value.returncode != 0
    assert "20" in str(refused.value)
    assert json.loads(out.getvalue())["status"] == "in_flight"
    assert DemoSeedRequest.objects.get().completed_at is None


def test_a_negative_wait_is_refused(signup, dispatched):
    signup("negative-wait@example.com")

    with pytest.raises(CommandError, match="0 or more seconds"):
        _run("--first-admin", "--wait", "-1")
    assert not DemoSeedRequest.objects.exists()


@pytest.mark.parametrize(
    "env",
    [{}, {"NO_STARTUP_DB_MUTATIONS": "true"}, {"ENV_TYPE": "production"}],
    ids=["unset", "mutations-off", "hosted-without-operator-job"],
)
def test_without_mutation_authority_nothing_is_written(
    signup, dispatched, monkeypatch, env
):
    organization = _organization(signup("refused@example.com"))
    monkeypatch.delenv("NO_STARTUP_DB_MUTATIONS")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if "ENV_TYPE" in env:
        monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")

    with pytest.raises(CommandError) as refused:
        _run("--org", str(organization.id))

    assert refused.value.returncode != 0
    assert "NO_STARTUP_DB_MUTATIONS" in str(refused.value)
    assert not DemoSeedRequest.objects.exists()
    assert dispatched == []


def _demo_rows(organization, *, project=True, dataset=True, deleted=False):
    """Demo data a sign-up before seed requests existed left behind."""
    from accounts.models.workspace import Workspace
    from model_hub.models.develop_dataset import Dataset
    from tracer.models.project import Project

    workspace = Workspace.no_workspace_objects.get(
        organization=organization, is_default=True
    )
    if project:
        Project.no_workspace_objects.create(
            name="Demo SQL Agent (Observe)",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            source="demo",
            deleted=deleted,
        )
    if dataset:
        Dataset.no_workspace_objects.create(
            name="Demo-dataset",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            source="demo",
            deleted=deleted,
        )


@pytest.mark.parametrize("deleted", [False, True], ids=["kept", "deleted-later"])
def test_an_organization_seeded_before_seed_requests_is_not_seeded_again(
    signup, dispatched, django_capture_on_commit_callbacks, deleted
):
    organization = _organization(signup("seeded-earlier@example.com"))
    _demo_rows(organization, deleted=deleted)

    result = _json(
        "--org", str(organization.id), capture=django_capture_on_commit_callbacks
    )

    assert result["status"] == "completed"
    request = DemoSeedRequest.objects.get(organization=organization)
    assert (request.traces_seeded, request.datasets_seeded) == (True, True)
    assert request.completed_at is not None
    assert dispatched == []


def test_only_the_missing_part_of_an_earlier_seed_is_queued(
    signup, dispatched, django_capture_on_commit_callbacks
):
    organization = _organization(signup("half-seeded@example.com"))
    _demo_rows(organization, dataset=False)

    result = _json(
        "--org", str(organization.id), capture=django_capture_on_commit_callbacks
    )

    assert result["status"] == "queued"
    request = DemoSeedRequest.objects.get(organization=organization)
    assert (request.traces_seeded, request.datasets_seeded) == (True, False)
    assert request.completed_at is None
    assert dispatched == [("seed_demo_data_activity", (str(organization.id),))]


def test_an_existing_seed_is_reported_even_without_an_active_admin(
    signup, dispatched, django_capture_on_commit_callbacks
):
    user = signup("left@example.com")
    organization = _organization(user)
    DemoSeedRequest.objects.create(
        user=user,
        organization=organization,
        traces_seeded=True,
        datasets_seeded=True,
        completed_at=timezone.now(),
    )
    User.objects.filter(pk=user.pk).update(is_active=False)

    result = _json(
        "--org", str(organization.id), capture=django_capture_on_commit_callbacks
    )

    assert result["status"] == "completed"
    assert dispatched == []


def test_admin_email_uses_the_default_workspace_organization(
    signup, dispatched, django_capture_on_commit_callbacks
):
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from accounts.services.workspace_membership import create_workspace_membership

    user = signup("two-orgs@example.com")
    own = _organization(user)
    other = _organization(signup("other-owner@example.com"))
    # The account administers a second organization and works in its default
    # workspace; it no longer works in its own default workspace.
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=other, role="Admin", level=Level.ADMIN
    )
    WorkspaceMembership.no_workspace_objects.filter(user=user).update(is_active=False)
    create_workspace_membership(
        workspace=Workspace.no_workspace_objects.get(
            organization=other, is_default=True
        ),
        user=user,
        role="workspace_admin",
        level=Level.WORKSPACE_ADMIN,
    )

    result = _json(
        "--admin-email", user.email, capture=django_capture_on_commit_callbacks
    )

    assert result["org_id"] == str(other.id)
    assert result["org_id"] != str(own.id)


def test_admin_email_of_a_member_is_refused(signup, dispatched):
    user = signup("plain-member@example.com")
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        level=Level.MEMBER, role="Member"
    )

    with pytest.raises(CommandError, match="not an active Owner or Admin"):
        _run("--admin-email", user.email)
    assert not DemoSeedRequest.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_json_stdout_holds_only_the_json_line_while_logs_go_to_stderr(capsys):
    # Transactional, as in a real run: the dispatch, and whatever it logs,
    # runs inside the command when its transaction commits.
    import logging

    with (
        patch("accounts.utils.is_cloud_env", return_value=False),
        patch("accounts.utils._fire_deployment_telemetry_registration"),
    ):
        user = first_signup(
            {
                "email": "clean-json@example.com",
                "full_name": "Clean Json",
                "password": PASSWORD,
            },
            seed_demo_data=False,
        )
    organization = _organization(user)
    handler = logging.StreamHandler(sys.stdout)
    root = logging.getLogger()
    root.addHandler(handler)
    noise = logging.getLogger("seed-demo-test")
    noise.setLevel(logging.INFO)

    def start_activity(*args, **kwargs):
        noise.warning("dispatch log line")
        raise TimeoutError("dispatch timed out")

    try:
        with patch("tfc.temporal.drop_in.start_activity", side_effect=start_activity):
            call_command(COMMAND, "--org", str(organization.id), "--json")
    finally:
        root.removeHandler(handler)

    captured = capsys.readouterr()
    assert [line for line in captured.out.splitlines() if line.strip()] == [
        json.dumps(
            {
                "org_id": str(organization.id),
                "request_id": str(organization.id),
                "status": "queued",
            }
        )
    ]
    assert "dispatch log line" in captured.err
    assert handler.stream is sys.stdout


def _manage_py(*args, **env):
    environment = {k: v for k, v in os.environ.items() if k not in GUARD_ENV}
    environment.update(
        DJANGO_SETTINGS_MODULE="tfc.settings.test",
        PG_DB=connection.settings_dict["NAME"],
        NO_STARTUP_DB_MUTATIONS="true",
        FUTURE_AGI_LICENSE_URL="http://127.0.0.1:9",
        # No Temporal server in the test stack: dispatch fails fast and the
        # recorded request waits for the recovery schedule.
        TEMPORAL_HOST="127.0.0.1:9",
    )
    environment.update(env)
    return subprocess.run(
        [sys.executable, "manage.py", *args],
        cwd=BACKEND_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
        start_new_session=True,
    )


@pytest.mark.django_db(transaction=True)
def test_the_command_runs_as_an_operator_job_and_nowhere_else():
    with (
        patch("accounts.utils.is_cloud_env", return_value=False),
        patch("accounts.utils._fire_deployment_telemetry_registration"),
    ):
        user = first_signup(
            {
                "email": "operator-run@example.com",
                "full_name": "Operator Run",
                "password": PASSWORD,
            },
            seed_demo_data=False,
        )
    organization_id = str(_organization(user).id)

    refused = _manage_py(COMMAND, "--org", organization_id)
    assert refused.returncode != 0
    assert f"{COMMAND} is disabled during mutation-free startup" in refused.stderr
    assert not DemoSeedRequest.objects.exists()

    first = _manage_py(COMMAND, "--first-admin", "--json", **OPERATOR_JOB)
    assert first.returncode == 0, first.stderr[-2000:]
    printed = [line for line in first.stdout.splitlines() if line.startswith("{")]
    assert json.loads(printed[-1]) == {
        "org_id": organization_id,
        "request_id": organization_id,
        "status": "queued",
    }
    assert DemoSeedRequest.objects.filter(organization_id=organization_id).count() == 1

    again = _manage_py(COMMAND, "--org", organization_id, "--json", **OPERATOR_JOB)
    assert again.returncode == 0, again.stderr[-2000:]
    printed = [line for line in again.stdout.splitlines() if line.startswith("{")]
    assert json.loads(printed[-1])["status"] == "in_flight"
    assert DemoSeedRequest.objects.count() == 1
