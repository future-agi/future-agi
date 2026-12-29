import io
import threading
import time

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection

from simulate.models import Persona
from simulate.services import insert_system_personas as seeder
from simulate.services.system_personas import SYSTEM_PERSONAS

TEMPLATE_IDS = {persona["persona_id"] for persona in SYSTEM_PERSONAS}
THREAD_TIMEOUT_S = 30


def _system():
    # all_objects: a soft-deleted row would still show up here.
    return Persona.all_objects.filter(persona_type=Persona.PersonaType.SYSTEM)


def _live_system_ids():
    # no_workspace_objects: live rows only, whatever workspace context is set.
    return sorted(
        Persona.no_workspace_objects.filter(
            persona_type=Persona.PersonaType.SYSTEM
        ).values_list("persona_id", flat=True)
    )


def _run():
    out, err = io.StringIO(), io.StringIO()
    call_command("seed_system_personas", stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


@pytest.mark.django_db
def test_a_fresh_database_gets_the_eighteen_built_in_personas():
    assert len(SYSTEM_PERSONAS) == 18
    assert not _system().exists()

    out, err = _run()

    assert set(_system().values_list("persona_id", flat=True)) == TEMPLATE_IDS
    assert _system().filter(deleted=False).count() == 18
    assert not _system().filter(organization__isnull=False).exists()
    assert not _system().filter(workspace__isnull=False).exists()
    assert "system personas: 18 of 18 present, 18 added" in out
    assert err == ""


@pytest.mark.django_db
def test_a_second_run_changes_nothing():
    _run()
    before = {(persona.pk, persona.updated_at) for persona in _system()}
    assert len(before) == 18

    report = seeder.insert_system_personas()  # the second run
    out, err = _run()  # and a third, through the command

    assert {(persona.pk, persona.updated_at) for persona in _system()} == before
    assert "system personas: 18 of 18 present, 0 added" in out
    assert "added system persona" not in out
    assert "kept system persona" not in out
    assert err == ""
    assert report.created == []
    assert report.modified == []
    assert report.extra == []
    assert report.duplicate == []
    assert report.readded == []
    assert report.failed == {}
    assert report.missing == []


@pytest.mark.django_db
def test_a_system_persona_not_in_the_template_is_kept_and_reported():
    _run()
    extra = Persona.no_workspace_objects.create(
        persona_type=Persona.PersonaType.SYSTEM,
        persona_id=999,
        name="Retired built-in",
    )

    out, _ = _run()

    extra.refresh_from_db()
    assert extra.deleted is False
    assert extra.name == "Retired built-in"
    assert f"kept system persona 999 ({extra.pk}): not in the template" in out
    assert _system().count() == 19


@pytest.mark.django_db
def test_a_modified_template_row_is_kept_and_reported():
    _run()
    row = _system().get(persona_id=1)
    # update() does not touch updated_at, so any later save of the row shows.
    Persona.all_objects.filter(pk=row.pk).update(
        name="Renamed by an operator", accent=["Indian"]
    )
    row.refresh_from_db()
    edited_at = row.updated_at

    report = seeder.insert_system_personas()
    out, _ = _run()

    row.refresh_from_db()
    assert row.name == "Renamed by an operator"
    assert row.accent == ["Indian"]
    assert row.updated_at == edited_at
    assert _system().filter(persona_id=1).count() == 1
    assert report.created == []
    assert report.modified == [(1, str(row.pk), ["accent", "name"])]
    assert report.duplicate == []
    assert (
        f"kept system persona 1 ({row.pk}): differs from the template in accent, name"
        in out
    )
    assert "system personas: 18 of 18 present, 0 added" in out


@pytest.mark.django_db
def test_a_duplicated_template_persona_is_kept_and_reported():
    _run()
    first = _system().get(persona_id=1)
    second = Persona.no_workspace_objects.create(
        persona_type=Persona.PersonaType.SYSTEM,
        persona_id=1,
        is_default=True,
        **seeder._template_fields(SYSTEM_PERSONAS[0]),
    )

    out, _ = _run()

    assert _system().filter(persona_id=1, deleted=False).count() == 2
    assert "kept 2 system personas with persona_id 1: duplicates" in out
    assert str(first.pk) in out
    assert str(second.pk) in out
    assert "differs" not in out
    assert "system personas: 18 of 18 present, 0 added" in out


@pytest.mark.django_db
def test_a_soft_deleted_template_persona_is_re_added_and_reported():
    _run()
    retired = _system().get(persona_id=2)
    retired.delete()  # BaseModel.delete is a soft delete

    out, _ = _run()

    retired.refresh_from_db()
    assert retired.deleted is True
    assert _system().filter(persona_id=2, deleted=False).count() == 1
    assert f"added system persona 2 beside soft-deleted {retired.pk}" in out
    assert "system personas: 18 of 18 present, 1 added" in out


@pytest.mark.django_db
def test_a_template_persona_that_cannot_be_inserted_fails_the_command(monkeypatch):
    # The first entry fails (name is NOT NULL); the 17 after it still go in.
    broken = [{**SYSTEM_PERSONAS[0], "name": None}, *SYSTEM_PERSONAS[1:]]
    monkeypatch.setattr(seeder, "SYSTEM_PERSONAS", broken)
    err = io.StringIO()

    with pytest.raises(
        CommandError, match=r"17 of 18 system personas present; missing \[1\]"
    ):
        call_command("seed_system_personas", stdout=io.StringIO(), stderr=err)

    assert set(_system().values_list("persona_id", flat=True)) == TEMPLATE_IDS - {1}
    assert "could not add system persona 1: IntegrityError" in err.getvalue()


def _another_session_waits_on_an_advisory_lock():
    """Poll until another session is blocked on an advisory lock (the second run)."""
    deadline = time.monotonic() + THREAD_TIMEOUT_S
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
            )
            if cursor.fetchone()[0]:
                return True
            time.sleep(0.05)
    return False


@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="the seeder's lock is pg_advisory_xact_lock, which only PostgreSQL has",
)
@pytest.mark.django_db(transaction=True)
def test_two_concurrent_runs_add_each_persona_once(monkeypatch):
    start = threading.Barrier(2, timeout=THREAD_TIMEOUT_S)
    holding = threading.Event()
    release = threading.Event()
    first_call = threading.Lock()
    template_fields = seeder._template_fields

    def hold_the_first_run(data):
        # Called inside the seeder's transaction, after its lock and its read of
        # the existing rows and before any insert. The first run to get here
        # waits, so the other run overlaps it while nothing is committed.
        if first_call.acquire(blocking=False):
            holding.set()
            release.wait(THREAD_TIMEOUT_S)
        return template_fields(data)

    monkeypatch.setattr(seeder, "_template_fields", hold_the_first_run)
    reports, errors = [], []

    def seed():
        try:
            start.wait()
            reports.append(seeder.insert_system_personas())
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=seed) for _ in range(2)]
    for thread in threads:
        thread.start()
    try:
        reached = holding.wait(THREAD_TIMEOUT_S)
        blocked = reached and _another_session_waits_on_an_advisory_lock()
    finally:
        release.set()
        for thread in threads:
            thread.join(THREAD_TIMEOUT_S)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert reached, "no run reached its inserts"
    assert blocked, "the second run did not wait on the first run's lock"
    assert len(reports) == 2
    assert sorted(len(report.created) for report in reports) == [0, 18]
    assert sorted(reports[0].created + reports[1].created) == list(range(1, 19))
    for report in reports:
        assert report.duplicate == []
        assert report.modified == []
        assert report.failed == {}
        assert report.missing == []
    assert _live_system_ids() == list(range(1, 19))


@pytest.mark.django_db
def test_a_workspace_persona_with_a_system_persona_id_is_left_alone(
    organization, workspace
):
    own = Persona.no_workspace_objects.create(
        persona_type=Persona.PersonaType.WORKSPACE,
        persona_id=1,
        name="Our own driver",
        organization=organization,
        workspace=workspace,
        accent=["Indian"],
    )
    before = Persona.no_workspace_objects.filter(pk=own.pk).values().get()

    first = seeder.insert_system_personas()
    second = seeder.insert_system_personas()

    assert Persona.no_workspace_objects.filter(pk=own.pk).values().get() == before
    assert first.created == list(range(1, 19))
    assert second.created == []
    for report in (first, second):
        assert report.extra == []
        assert report.modified == []
        assert report.duplicate == []
        assert report.failed == {}
        assert report.missing == []
        assert str(own.pk) not in repr(report)
    built_in = Persona.no_workspace_objects.get(
        persona_type=Persona.PersonaType.SYSTEM, persona_id=1
    )
    assert built_in.pk != own.pk
    assert built_in.organization_id is None
    assert built_in.workspace_id is None
    assert built_in.name == SYSTEM_PERSONAS[0]["name"]
    assert _live_system_ids() == list(range(1, 19))
    assert Persona.no_workspace_objects.filter(persona_id=1).count() == 2
