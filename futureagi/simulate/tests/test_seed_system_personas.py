import io

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from simulate.models import Persona
from simulate.services import insert_system_personas as seeder
from simulate.services.system_personas import SYSTEM_PERSONAS

TEMPLATE_IDS = {persona["persona_id"] for persona in SYSTEM_PERSONAS}


def _system():
    # all_objects: a soft-deleted row would still show up here.
    return Persona.all_objects.filter(persona_type=Persona.PersonaType.SYSTEM)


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

    out, err = _run()
    report = seeder.insert_system_personas()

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
    Persona.all_objects.filter(pk=row.pk).update(
        name="Renamed by an operator", accent=["Indian"]
    )

    out, _ = _run()

    row.refresh_from_db()
    assert row.name == "Renamed by an operator"
    assert row.accent == ["Indian"]
    assert _system().filter(persona_id=1).count() == 1
    assert f"kept system persona 1 ({row.pk}): differs" in out
    assert "differs from the template in accent, name" in out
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
