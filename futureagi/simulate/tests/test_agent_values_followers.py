"""A values-only change on built environments: the followers it moves get no rebuild
card, now or at a later reconcile; an open card never outlives the values it names;
and production, once moved by hand, stays where it was put."""

import copy
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessEnvironmentVersion,
    HarnessNudge,
    HostedHarnessJob,
    RunTest,
)
from simulate.serializers.harness_environment import HarnessNudgeSerializer
from simulate.services import harness_agent_versions as versions
from simulate.services.harness_agent_changes import HeadResult
from simulate.services.harness_versioning import nudges, rebuild, validation
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.harness_validation import (
    prove_pair,
    running_validations,
    settle_validations,
)
from simulate.tests.test_agent_values import _retargeted, _set, _store_reading
from simulate.tests.test_agent_versions_api import NUDGE, _change
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import (
    _connect,
    _following,
    _pinned,
)
from simulate.tests.test_harness_nudges import BASE, _answer
from simulate.tests.test_harness_nudges import (
    started as started,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_versioning_assembly import _environment
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_versioning_rebuild import (
    _turn,
)
from simulate.tests.test_harness_versioning_rebuild import (
    inline as inline,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.django_db

START = "simulate.temporal.client.start_hosted_harness_gateway_workflow"
CHECK = (
    "simulate.tasks.harness_agent_versions.preflight_harness_agent_version.apply_async"
)
HEAD = "simulate.services.harness_agent_changes.github_head"
State = HarnessNudge.State


@pytest.fixture(autouse=True)
def nudges_and_certify_on(settings, monkeypatch):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_VERSIONING_NUDGES_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"
    monkeypatch.setattr(validation, "unread", lambda _agent, _runtime: False)
    with patch(START), patch(CHECK):
        yield


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def world(
    auth_client,
    user,
    workspace,
    storage,
    agent,
    started,
    settings,
    django_capture_on_commit_callbacks,
):
    return World(
        auth_client,
        user,
        workspace,
        storage,
        agent,
        settings,
        django_capture_on_commit_callbacks,
    )


class World:
    """A connected agent in production and a versioned, built environment on it."""

    def __init__(self, client, user, workspace, storage, agent, settings, committed):
        self.client, self.agent = client, agent
        self.settings, self.committed = settings, committed
        self.first = _connect(agent)
        with patch(NUDGE):
            _preflight(self.first)
        _store_reading(self.first)
        self.env = self.build(user, workspace, storage, "values-world")
        # Built with a value the later changes keep, change or remove.
        self.base = self.values(secret_values={"DB_URL": "pg://one"})
        self.built_with(self.base)
        HarnessNudge.no_workspace_objects.filter(job=self.env).delete()
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True

    def build(self, user, workspace, storage, key):
        env = _environment(user, workspace, key, storage)
        RunTest.objects.filter(id=env.run_test_id).update(
            agent_definition=self.agent, agent_version=self.first
        )
        HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(
            agent_version_id=self.first.id
        )
        env.refresh_from_db()
        _following(env)
        prove_pair(env)
        self.env = env
        self.built_with(self.first.id)
        return env

    def built_with(self, version_id):
        HarnessEnvironmentVersion.no_workspace_objects.filter(
            id=self.env.environment_version_id
        ).update(agent_version_id=version_id)
        self.env.refresh_from_db()

    def version(self, version_id):
        return AgentVersion.objects.get(id=version_id)

    def check(self, version_id, *, read=True):
        """The version's check passes, and every validation it started passes."""
        if read:
            _store_reading(self.version(version_id))
        with self.committed(execute=True):
            _preflight(self.version(version_id))
        with self.committed(execute=True):
            settle_validations(self.env)
        self.env.refresh_from_db()

    def values(self, *, read=True, **body):
        with self.committed(execute=True):
            saved = _set(self.client, self.agent, **body)
        version_id = saved["version"]["id"]
        self.check(version_id, read=read)
        return version_id

    def code(self, *, production=True, document=None, head="b"):
        with patch(HEAD, return_value=HeadResult("ok", head * 40)):
            synced = _change(self.client, self.agent, kind="sync").json()
        version_id = synced["version"]["id"]
        if document is None:
            _store_reading(self.version(version_id))
        else:
            _store(version_id, document)
        with self.committed(execute=True):
            _preflight(self.version(version_id))
        if production:
            with self.committed(execute=True):
                versions.promote_to_production(self.version(version_id))
            with self.committed(execute=True):
                settle_validations(self.env)
        self.env.refresh_from_db()
        return version_id

    def reconcile(self):
        with self.committed(execute=True):
            nudges.reconcile_environment_nudges(self.env.id)

    def cards(self, *states):
        rows = HarnessNudge.no_workspace_objects.filter(
            job=self.env, target=HarnessNudge.Target.ENVIRONMENT
        ).order_by("created_at")
        if states:
            rows = rows.filter(state__in=states)
        return [(str(row.trigger_agent_version_id), row.state) for row in rows]

    @property
    def open_cards(self):
        return self.cards(State.PENDING, State.FAILED)

    @property
    def default(self):
        self.env.refresh_from_db()
        return str(self.env.agent_version_id)


def _store(version_id, document):
    from simulate.services.agent_setup import store_agent

    assert store_agent(agent_version_id=version_id, agent=document, sdk_version="0.2.3")


def _with_a_new_tool():
    from simulate.tests.test_agent_setup_service import source_agent

    document = copy.deepcopy(source_agent())
    tool = copy.deepcopy(document["tools"][0])
    tool["name"] = "brand_new_tool"
    document["tools"].append(tool)
    return document


CHANGES = {
    "change": {"secret_values": {"DB_URL": "pg://two"}},
    "add": {"secret_values": {"MORE": "more"}},
    "remove": {"remove_names": ["DB_URL"]},
}


# --- a follower moves with no card, and none comes later ----------------------------


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_a_built_follower_moves_with_no_card_and_none_at_a_reconcile(world, change):
    version_id = world.values(**CHANGES[change])

    assert world.version(version_id).status == "active"
    assert world.default == version_id
    assert world.cards() == []

    world.reconcile()

    assert world.cards() == []


def test_with_certifying_off_a_changed_value_moves_it_with_no_card_either(world):
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False

    version_id = world.values(**CHANGES["change"])
    world.reconcile()

    assert world.default == version_id
    assert world.cards() == []


def test_a_follower_waiting_for_its_validation_gets_no_card_once_moved(world):
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["add"])
    version_id = saved["version"]["id"]
    _store_reading(world.version(version_id))
    with world.committed(execute=True):
        _preflight(world.version(version_id))
    assert world.default == world.base
    assert len(running_validations(world.env)) == 1

    with world.committed(execute=True):
        settle_validations(world.env)

    assert world.default == version_id
    assert world.cards() == []


def test_two_values_changes_in_a_row_raise_no_card(world):
    world.values(**CHANGES["change"])
    version_id = world.values(**CHANGES["add"])
    world.reconcile()

    assert world.default == version_id
    assert world.cards() == []


def test_a_version_never_read_still_moves_its_followers(world):
    # The code is the follower's own, so there is nothing to compare.
    version_id = world.values(read=False, **CHANGES["change"])

    assert world.default == version_id
    assert world.cards() == []


def test_a_follower_moved_by_hand_to_the_new_code_moves_with_its_values(world):
    code = world.code(production=False, document=_with_a_new_tool())
    with world.committed(execute=True):
        versions.promote_to_production(world.version(code))
    with world.committed(execute=True):
        versions.make_default(world.version(code), world.env, user=None)
        settle_validations(world.env)
    assert world.default == code

    # Its world was built from the older code; its default is the production code.
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    version_id = saved["version"]["id"]
    _store(version_id, _with_a_new_tool())
    world.check(version_id, read=False)

    assert world.default == version_id


def test_a_follower_left_on_older_code_is_not_moved_by_a_values_change(world):
    # The code change was too big to apply, so it was only offered here.
    code = world.code(document=_with_a_new_tool())
    assert world.default == world.base
    assert world.open_cards == [(code, State.PENDING)]

    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    version_id = saved["version"]["id"]
    _store(version_id, _with_a_new_tool())
    world.check(version_id, read=False)

    assert world.version(version_id).status == "active"
    assert world.default == world.base
    # The open offer names the version with today's values, not the older one.
    assert world.open_cards == [(version_id, State.PENDING)]


def test_a_follower_on_older_code_that_still_fits_moves_with_a_card(world):
    # What changed for this one is the code too, so its rebuild is still offered.
    code = world.code(production=False)
    with world.committed(execute=True):
        versions.make_production(world.version(code))
    assert world.default == world.base

    version_id = world.values(**CHANGES["change"])

    assert world.default == version_id
    assert world.open_cards == [(version_id, State.PENDING)]


def test_a_move_from_other_code_than_was_listed_is_not_one_of_values_alone(world):
    code = world.code(production=False)
    activate_on = versions._activate_on

    def moved_first(environment_id, *args, **kwargs):
        # After the followers were listed, before this one is locked.
        HostedHarnessJob.no_workspace_objects.filter(id=environment_id).update(
            agent_version_id=code
        )
        world.built_with(code)
        return activate_on(environment_id, *args, **kwargs)

    with patch.object(versions, "_activate_on", moved_first):
        version_id = _adds_a_name(world)

    [job] = running_validations(world.env)
    assert job.payload["metadata"]["validation_move"]["quiet"] is False

    # Kept on that code by hand while the move waits: production is not offered.
    with world.committed(execute=True):
        _by_hand(world, code, "make")
    with world.committed(execute=True):
        settle_validations(world.env)
    world.reconcile()

    assert world.default == code
    assert _cards_of(world, version_id) == []


# --- an open card does not outlive the values it names --------------------------------


@pytest.mark.parametrize("state", [State.PENDING, State.FAILED])
def test_an_open_code_card_names_the_version_with_todays_values(world, state):
    code = world.code()
    assert world.default == code
    assert world.open_cards == [(code, State.PENDING)]
    HarnessNudge.no_workspace_objects.filter(job=world.env).update(state=state)

    version_id = world.values(**CHANGES["change"])

    assert world.default == version_id
    assert world.open_cards == [(version_id, State.PENDING)]
    assert (code, State.REPLACED) in world.cards()


# A changed value moves the follower at once, an added name after its validation.
@pytest.mark.parametrize("change", ["change", "add"])
@pytest.mark.parametrize("state", [State.PENDING, State.FAILED])
def test_the_old_card_is_closed_with_the_move_not_by_a_later_task(world, state, change):
    code = world.code()
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    HarnessNudge.no_workspace_objects.filter(id=card.id).update(state=state)

    # Nothing scheduled after the move runs.
    with patch.object(nudges, "_start"):
        version_id = world.values(**CHANGES[change])

    assert world.default == version_id
    card.refresh_from_db()
    assert (str(card.trigger_agent_version_id), card.state) == (code, State.REPLACED)
    response = _answer(world.client, world.env, card, "yes")
    assert response.status_code == 409, response.content
    assert world.default == version_id


def test_an_offer_to_a_follower_left_behind_is_closed_without_a_later_task(world):
    code = world.code(document=_with_a_new_tool())
    assert world.default == world.base
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)

    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    version_id = saved["version"]["id"]
    _store(version_id, _with_a_new_tool())
    # Nothing scheduled after production moves runs.
    with patch.object(nudges, "_start"):
        world.check(version_id, read=False)

    assert world.version(version_id).status == "active"
    assert world.default == world.base
    card.refresh_from_db()
    assert (str(card.trigger_agent_version_id), card.state) == (code, State.REPLACED)
    # Its own card stands in for it, so it names no reason of its own.
    assert card.error is None


def test_a_code_card_is_kept_where_the_build_records_no_agent_version(world):
    world.built_with(None)
    code = world.code()
    assert world.open_cards == [(code, State.PENDING)]

    version_id = world.values(**CHANGES["change"])

    # The code is still to rebuild, from the version the environment had before it.
    assert world.default == version_id
    assert world.open_cards == [(version_id, State.PENDING)]


def test_a_rebuild_already_running_does_not_take_the_older_version_back(world):
    code = world.code()
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        answered = _answer(world.client, world.env, card, "yes")
    assert answered.status_code == 200, answered.content
    card.refresh_from_db()
    assert card.state == State.QUEUED

    version_id = world.values(**CHANGES["change"])
    assert world.default == version_id

    locked = HostedHarnessJob.no_workspace_objects.get(id=world.env.id)
    card.refresh_from_db()
    assert str(card.trigger_agent_version_id) == code
    assert (
        rebuild._agent_move_refusal(locked, card, world.version(code))
        == "values_changed"
    )


# --- no card puts a changed or removed value back -------------------------------------


@pytest.fixture
def older_offer(world):
    """An offer of newer code, not production, then a change of a value since."""
    code = world.code(production=False)
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    assert world.open_cards == [(code, State.PENDING)]

    def change(change="change"):
        version_id = world.values(**CHANGES[change])
        assert world.default == version_id
        card.refresh_from_db()
        return version_id

    return card, change


@pytest.mark.parametrize("change", sorted(CHANGES))
@pytest.mark.parametrize("state", [State.PENDING, State.FAILED])
def test_an_offer_made_before_a_value_changed_is_closed_with_its_reason(
    world, older_offer, state, change
):
    card, change_value = older_offer
    HarnessNudge.no_workspace_objects.filter(id=card.id).update(
        state=state, error={"code": "turn_failed"} if state == State.FAILED else None
    )

    # Nothing scheduled after the move runs.
    with patch.object(nudges, "_start"):
        change_value(change)

    assert (card.state, card.error) == (State.REPLACED, {"code": "values_changed"})
    assert world.open_cards == []


@pytest.mark.parametrize("look", ["first", "locked"])
@pytest.mark.parametrize("state", [State.PENDING, State.FAILED])
def test_a_yes_to_it_is_refused_before_the_code_is_read(
    world, older_offer, state, look
):
    card, change_value = older_offer
    version_id = change_value()
    # As left open by an environment the change had not reached.
    HarnessNudge.no_workspace_objects.filter(id=card.id).update(state=state, error=None)

    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)) as facts:
        if look == "first":
            answered = _answer(world.client, world.env, card, "yes")
        else:
            # The value changed while the code was read.
            with patch.object(rebuild, "_refuse_older_values"):
                answered = _answer(world.client, world.env, card, "yes")

    assert answered.status_code == 409, answered.content
    assert facts.called is (look == "locked")
    card.refresh_from_db()
    assert (card.state, card.error) == (State.REPLACED, {"code": "values_changed"})
    assert world.default == version_id
    assert world.open_cards == []


@pytest.mark.parametrize("look", ["first", "locked"])
def test_it_is_not_offered_again(world, older_offer, look):
    card, change_value = older_offer
    change_value()
    real, calls = nudges._superseded, []

    def superseded(*args):
        calls.append(args)
        return False if look == "locked" and len(calls) == 1 else real(*args)

    with (
        patch.object(nudges, "_superseded", superseded),
        patch.object(nudges, "diff_facts", return_value=dict(card.facts)),
    ):
        raised = nudges.raise_environment_nudge(
            world.env.id, card.trigger_agent_version_id, default_moved=False
        )

    assert raised is None
    assert len(calls) == (2 if look == "locked" else 1)
    assert world.open_cards == []


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_the_next_sync_offers_its_code_with_todays_values(world, older_offer, change):
    card, change_value = older_offer
    production = change_value(change)

    synced = world.code(production=False)

    assert synced != str(card.trigger_agent_version_id)
    assert versions._own_fingerprints(synced) == versions._own_fingerprints(production)
    assert world.open_cards == [(synced, State.PENDING)]


def test_a_rebuild_stopped_after_a_value_changed_cannot_be_run_again(world):
    code = world.code()
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        assert _answer(world.client, world.env, card, "yes").status_code == 200
    version_id = world.values(**CHANGES["change"])
    assert world.open_cards == []

    # Nothing scheduled after it stops runs.
    with patch.object(nudges, "_start"):
        stopped = rebuild.stop_rebuild(world.env, card.id, user=None)

    assert (str(stopped.trigger_agent_version_id), stopped.state) == (
        code,
        State.REPLACED,
    )
    # Its code is offered at once, with today's value.
    assert world.default == version_id
    assert world.open_cards == [(version_id, State.PENDING)]
    assert _answer(world.client, world.env, card, "yes").status_code == 409


def test_a_rebuild_stopped_with_no_value_changed_can_be_run_again(world):
    code = world.code()
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        assert _answer(world.client, world.env, card, "yes").status_code == 200

    rebuild.stop_rebuild(world.env, card.id, user=None)

    assert world.open_cards == [(code, State.FAILED)]


@pytest.mark.parametrize("follows", ["pinned", "left-behind"])
def test_an_environment_being_built_keeps_an_offer_of_todays_values(world, follows):
    document = _with_a_new_tool() if follows == "left-behind" else None
    if follows == "pinned":
        _pinned(world.env)
    code = world.code(document=document)
    assert world.default == world.base
    assert world.open_cards == [(code, State.PENDING)]
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        state=HostedHarnessJob.State.RUNNING
    )

    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    version_id = saved["version"]["id"]
    if document is not None:
        _store(version_id, document)
    world.check(version_id, read=document is None)

    assert world.version(version_id).status == "active"
    assert world.default == world.base
    assert world.open_cards == [(version_id, State.PENDING)]
    [card] = HarnessNudge.no_workspace_objects.filter(
        job=world.env, state=State.PENDING
    )
    assert card.facts["agent_default_moved"] is False

    # An ordinary raise later finds it.
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    world.reconcile()
    assert world.open_cards == [(version_id, State.PENDING)]


@pytest.mark.parametrize("certify", [True, False])
def test_a_code_card_turned_down_is_not_asked_again_by_a_values_change(world, certify):
    code = world.code()
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    assert _answer(world.client, world.env, card, "no").status_code == 200
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = certify

    version_id = world.values(**CHANGES["change"])
    world.reconcile()

    assert world.default == version_id
    assert world.cards() == [(code, State.ANSWERED_NO)]


def test_a_pinned_environment_stays_and_is_offered_nothing(world):
    _pinned(world.env)

    version_id = world.values(**CHANGES["change"])
    world.reconcile()

    assert world.version(version_id).status == "active"
    assert world.default == world.base
    assert world.cards() == []


def test_an_offer_open_on_a_pinned_environment_names_todays_values(world):
    _pinned(world.env)
    code = world.code()
    assert world.default == world.base
    assert world.open_cards == [(code, State.PENDING)]

    version_id = world.values(**CHANGES["change"])

    assert world.default == world.base
    assert world.open_cards == [(version_id, State.PENDING)]


def test_a_card_that_names_the_pinned_version_itself_stays(world):
    code = world.code()
    assert world.open_cards == [(code, State.PENDING)]
    _pinned(world.env)

    world.values(**CHANGES["change"])

    assert world.default == code
    # Not closed and raised again either.
    assert world.cards() == [(code, State.PENDING)]


def test_an_offer_of_production_whose_rebuild_fails_is_not_taken_by_an_older_default(
    world,
):
    _, newer = _waits(world)
    with world.committed(execute=True):
        _by_hand(world, world.default)
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    assert str(card.trigger_agent_version_id) == newer
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        assert _answer(world.client, world.env, card, "yes").status_code == 200

    rebuild.stop_rebuild(world.env, card.id, user=None)

    assert world.cards() == [(newer, State.FAILED)]


def _a_card_for_built_code(world):
    """A card, raised by hand, for the code the environment is built with."""
    version_id = world.values(**CHANGES["change"])
    for one in (world.base, version_id):
        with world.committed(execute=True):
            versions.promote_to_production(world.version(one))
        with world.committed(execute=True):
            settle_validations(world.env)
    assert world.open_cards == [(version_id, State.PENDING)]
    return version_id


def test_no_card_is_written_for_the_code_it_was_built_with(world):
    _a_card_for_built_code(world)
    newer = _adds_a_name(world)

    # Nothing scheduled after the move runs.
    with patch.object(nudges, "_start"), world.committed(execute=True):
        settle_validations(world.env)

    assert world.default == newer
    assert world.open_cards == []
    assert _cards_of(world, newer) == []


def test_an_offer_held_behind_the_closed_card_is_raised(world):
    version_id = _a_card_for_built_code(world)
    newer = _adds_a_name(world)
    # Made while the change waits, so it is held behind the default's card.
    code = world.code(production=False)
    assert world.open_cards == [(version_id, State.PENDING)]

    with world.committed(execute=True):
        settle_validations(world.env)

    assert world.default == newer
    assert world.open_cards == [(code, State.PENDING)]


def test_no_card_is_written_behind_a_newer_offer_turned_down(world):
    _pinned(world.env)
    code = world.code()
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    version_id = saved["version"]["id"]
    other = world.code(production=False, document=_with_a_new_tool(), head="c")
    [offer] = HarnessNudge.no_workspace_objects.filter(
        job=world.env, state=State.PENDING
    )
    assert str(offer.trigger_agent_version_id) == other
    assert _answer(world.client, world.env, offer, "no").status_code == 200
    # A rebuild of the code, picked by hand, was stopped; then its version was left.
    with world.committed(execute=True):
        _by_hand(world, code, "make")
    with world.committed(execute=True):
        settle_validations(world.env)
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        assert _answer(world.client, world.env, card, "yes").status_code == 200
    rebuild.stop_rebuild(world.env, card.id, user=None)
    with world.committed(execute=True):
        _by_hand(world, world.base, "make")
    with world.committed(execute=True):
        settle_validations(world.env)
    assert world.open_cards == [(code, State.FAILED)]

    world.check(version_id)

    assert world.version(version_id).status == "active"
    assert world.open_cards == []
    assert _cards_of(world, version_id) == []


def _moved_by_hand(world, *version_ids):
    for one in version_ids:
        with world.committed(execute=True):
            versions.promote_to_production(world.version(one))
        with world.committed(execute=True):
            settle_validations(world.env)


def test_a_card_made_after_the_same_rebuild_was_turned_down_is_followed(world):
    world.code()
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    assert _answer(world.client, world.env, card, "no").status_code == 200
    version_id = world.values(**CHANGES["change"])
    assert world.default == version_id
    assert world.open_cards == []
    _moved_by_hand(world, world.base, version_id)
    assert world.open_cards == [(version_id, State.PENDING)]

    newer = world.values(**CHANGES["add"])

    assert world.default == newer
    assert _cards_of(world, version_id) == [State.REPLACED]
    assert world.open_cards == [(newer, State.PENDING)]


def test_no_card_is_written_where_the_same_rebuild_was_turned_down_since(world):
    code = world.code()
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        assert _answer(world.client, world.env, card, "yes").status_code == 200
    version_id = world.values(**CHANGES["change"])
    _moved_by_hand(world, world.base, version_id)
    later = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    assert str(later.trigger_agent_version_id) == version_id
    assert _answer(world.client, world.env, later, "no").status_code == 200

    rebuild.stop_rebuild(world.env, card.id, user=None)

    assert _cards_of(world, code) == [State.REPLACED]
    assert _cards_of(world, version_id) == [State.ANSWERED_NO]
    assert world.open_cards == []


def test_no_card_is_written_while_the_same_rebuild_runs(world):
    code = world.code()
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        assert _answer(world.client, world.env, card, "yes").status_code == 200
    version_id = world.values(**CHANGES["change"])
    _moved_by_hand(world, world.base, version_id)
    assert world.open_cards == [(version_id, State.PENDING)]

    newer = world.values(**CHANGES["add"])

    assert world.default == newer
    assert _cards_of(world, code) == [State.QUEUED]
    assert _cards_of(world, version_id) == [State.REPLACED]
    assert world.open_cards == []


def test_a_rebuild_stopped_names_the_default_where_production_is_other_code(world):
    other = world.code(production=False, document=_with_a_new_tool())
    code = world.code(head="c")
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        assert _answer(world.client, world.env, card, "yes").status_code == 200
    version_id = world.values(**CHANGES["change"])
    # It needs a rebuild of its own, so this environment stays.
    with world.committed(execute=True):
        versions.promote_to_production(world.version(other))
    assert world.version(other).status == "active"
    assert world.default == version_id

    # Nothing scheduled after it stops runs.
    with patch.object(nudges, "_start"):
        rebuild.stop_rebuild(world.env, card.id, user=None)

    assert _cards_of(world, code) == [State.REPLACED]
    assert world.open_cards == [(version_id, State.PENDING)]


def test_no_card_is_written_for_the_version_it_was_built_with(world):
    _pinned(world.env)
    built = world.values(**CHANGES["change"])
    with world.committed(execute=True):
        _by_hand(world, built, "make")
    with world.committed(execute=True):
        settle_validations(world.env)
    world.built_with(built)
    # A rebuild of the older version, picked by hand, was stopped; then it was left.
    with world.committed(execute=True):
        _by_hand(world, world.base, "make")
    with world.committed(execute=True):
        settle_validations(world.env)
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    assert str(card.trigger_agent_version_id) == world.base
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        assert _answer(world.client, world.env, card, "yes").status_code == 200
    rebuild.stop_rebuild(world.env, card.id, user=None)
    with world.committed(execute=True):
        _by_hand(world, built, "make")
    with world.committed(execute=True):
        settle_validations(world.env)
    before = _cards_of(world, built)
    assert world.open_cards == [(world.base, State.FAILED)]

    _adds_a_name(world)

    assert world.default == built
    assert _cards_of(world, world.base) == [State.REPLACED]
    assert _cards_of(world, built) == before


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_the_card_written_with_a_move_names_what_the_change_changed(world, change):
    world.code()
    [old] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    assert not any(old.facts["variables"].values())

    # Nothing scheduled after the move runs.
    with patch.object(nudges, "_start"):
        version_id = world.values(**CHANGES[change])

    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    assert str(card.trigger_agent_version_id) == version_id
    named = {key: names for key, names in card.facts["variables"].items() if names}
    assert (
        named
        == {
            "change": {"changed": ["DB_URL"]},
            "add": {"added": ["MORE"]},
            "remove": {"removed": ["DB_URL"]},
        }[change]
    )


def test_a_card_for_production_is_not_one_of_a_moved_default(world):
    _pinned(world.env)
    code = world.code()
    # A rebuild of the code, picked by hand, was stopped; then its version was left.
    with world.committed(execute=True):
        _by_hand(world, code, "make")
    with world.committed(execute=True):
        settle_validations(world.env)
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    assert card.facts["agent_default_moved"] is True
    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        assert _answer(world.client, world.env, card, "yes").status_code == 200
    rebuild.stop_rebuild(world.env, card.id, user=None)
    with world.committed(execute=True):
        _by_hand(world, world.base, "make")
    with world.committed(execute=True):
        settle_validations(world.env)

    # Nothing scheduled after it runs.
    with patch.object(nudges, "_start"):
        version_id = world.values(**CHANGES["change"])

    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    assert str(card.trigger_agent_version_id) == version_id
    assert card.facts["agent_default_moved"] is False


# --- made production or the default by hand: cards as before ---------------------------


def test_a_version_made_production_by_hand_raises_its_card(world):
    version_id = world.values(**CHANGES["change"])
    assert world.cards() == []

    for one in (world.base, version_id):
        with world.committed(execute=True):
            versions.promote_to_production(world.version(one))
        with world.committed(execute=True):
            settle_validations(world.env)

    assert world.default == version_id
    assert world.open_cards == [(version_id, State.PENDING)]


def test_a_default_moved_by_hand_raises_its_card(world):
    version_id = world.values(**CHANGES["change"])
    for one in (world.base, version_id):
        with world.committed(execute=True):
            versions.make_default(world.version(one), world.env, user=None)
        with world.committed(execute=True):
            settle_validations(world.env)
    world.reconcile()

    assert world.default == version_id
    assert world.open_cards == [(version_id, State.PENDING)]


# --- a move that did not go through at once -------------------------------------------


def test_a_retry_after_one_follower_failed_moves_it_with_no_card(world):
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    version_id = saved["version"]["id"]
    _store_reading(world.version(version_id))
    real = versions._activate_on
    calls = []

    def failing_once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("blip")
        return real(*args, **kwargs)

    with patch.object(versions, "_activate_on", side_effect=failing_once):
        with pytest.raises(RuntimeError), world.committed(execute=True):
            _preflight(world.version(version_id))
        with world.committed(execute=True):
            versions.preflight_agent_version(world.version(version_id))
        with world.committed(execute=True):
            settle_validations(world.env)
    world.reconcile()

    assert world.default == version_id
    assert world.cards() == []


def test_a_busy_follower_moves_with_no_card_once_free(world):
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        state=HostedHarnessJob.State.RUNNING
    )
    version_id = world.values(**CHANGES["change"])
    assert world.default == world.base

    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    # Saved again meanwhile: the same values change nothing.
    with world.committed(execute=True):
        _set(world.client, world.agent, **CHANGES["change"])
    with world.committed(execute=True):
        outcome = rebuild.retry_deferred_activations(version_id)
    with world.committed(execute=True):
        settle_validations(world.env)
    world.reconcile()

    assert set(outcome) == {str(world.env.id)}
    assert world.default == version_id
    assert world.cards() == []


def test_a_follower_pinned_while_its_move_waits_stays_and_gets_no_card(world):
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["add"])
    version_id = saved["version"]["id"]
    _store_reading(world.version(version_id))
    with world.committed(execute=True):
        _preflight(world.version(version_id))
    assert len(running_validations(world.env)) == 1
    world.env.refresh_from_db()
    _pinned(world.env)

    with world.committed(execute=True):
        settle_validations(world.env)

    assert world.version(version_id).status == "active"
    assert world.default == world.base
    assert world.cards() == []


@pytest.mark.parametrize("offer", [True, False])
@pytest.mark.parametrize("wait", ["validation", "busy"])
def test_pinned_while_its_move_waits_an_open_offer_names_todays_values(
    world, wait, offer
):
    if offer:
        # The code change was too big to apply, so it was only offered here.
        code = world.code(document=_with_a_new_tool())
        assert world.open_cards == [(code, State.PENDING)]
    if wait == "busy":
        HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["add"])
    version_id = saved["version"]["id"]
    _store_reading(world.version(version_id))
    with world.committed(execute=True):
        _preflight(world.version(version_id))
    assert len(running_validations(world.env)) == (wait == "validation")
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    world.env.refresh_from_db()
    _pinned(world.env)

    with world.committed(execute=True):
        rebuild.retry_deferred_activations(version_id)
    with world.committed(execute=True):
        settle_validations(world.env)

    assert world.version(version_id).status == "active"
    assert world.default == world.base
    assert world.open_cards == ([(version_id, State.PENDING)] if offer else [])


def test_pinned_while_busy_an_offer_of_its_code_with_older_values_is_replaced(world):
    # Preparing was off, so a name added could only be offered here.
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    offered = world.values(**CHANGES["add"])
    assert world.open_cards == [(offered, State.PENDING)]
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    rows = HostedHarnessJob.no_workspace_objects.filter(id=world.env.id)
    rows.update(state=HostedHarnessJob.State.RUNNING)
    version_id = world.values(**CHANGES["change"])
    assert str(world.env.id) in versions.quiet_requests(version_id)
    rows.update(state=HostedHarnessJob.State.COMPLETED)
    world.env.refresh_from_db()
    _pinned(world.env)

    with world.committed(execute=True):
        rebuild.retry_deferred_activations(version_id)

    assert world.default == world.base
    assert world.open_cards == [(version_id, State.PENDING)]


@pytest.mark.parametrize("wait", ["failed", "busy"])
def test_a_move_made_late_closes_the_old_card_with_it(world, wait):
    code = world.code()
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    version_id = saved["version"]["id"]
    _store_reading(world.version(version_id))
    if wait == "failed":
        blip = patch.object(versions, "_activate_on", side_effect=RuntimeError("blip"))
        with blip, pytest.raises(RuntimeError), world.committed(execute=True):
            _preflight(world.version(version_id))
    else:
        rows = HostedHarnessJob.no_workspace_objects.filter(id=world.env.id)
        rows.update(state=HostedHarnessJob.State.RUNNING)
        with world.committed(execute=True):
            _preflight(world.version(version_id))
        rows.update(state=HostedHarnessJob.State.COMPLETED)
    assert world.default == code
    assert world.open_cards == [(code, State.PENDING)]

    # Nothing scheduled after the move runs.
    with patch.object(nudges, "_start"), world.committed(execute=True):
        if wait == "failed":
            versions.preflight_agent_version(world.version(version_id))
        else:
            rebuild.retry_deferred_activations(version_id)

    assert world.default == version_id
    card.refresh_from_db()
    assert (str(card.trigger_agent_version_id), card.state) == (code, State.REPLACED)


# --- production, once moved by hand, stays --------------------------------------------


@pytest.mark.parametrize("environment", [True, False])
def test_a_late_second_activation_leaves_a_rollback_by_hand_alone(world, environment):
    if not environment:
        HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
            deleted=True
        )
    version_id = world.values(**CHANGES["change"])
    with world.committed(execute=True):
        versions.promote_to_production(world.version(world.base))

    with world.committed(execute=True):
        versions.preflight_agent_version(world.version(version_id))

    assert world.version(world.base).status == "active"
    assert world.version(version_id).status == "archived"


# --- an earlier value set again ------------------------------------------------------


def _back_and_forth(world):
    """A value changed, changed again, and set back: what each change made."""
    earlier = world.values(**CHANGES["change"])
    other = world.values(secret_values={"DB_URL": "pg://three"})
    return earlier, other, world.values(**CHANGES["change"])


def test_an_earlier_value_set_again_makes_a_new_version_followers_move_to(world):
    earlier, _, again = _back_and_forth(world)
    world.reconcile()

    assert again != earlier
    assert world.version(again).status == "active"
    assert world.version(earlier).status == "archived"
    assert world.default == again
    assert world.cards() == []


def test_a_late_second_activation_after_that_leaves_a_rollback_by_hand_alone(world):
    _, other, again = _back_and_forth(world)
    with world.committed(execute=True):
        versions.promote_to_production(world.version(other))
    with world.committed(execute=True):
        settle_validations(world.env)

    for late in (versions.preflight_agent_version, versions.activate_agent_version):
        with world.committed(execute=True):
            late(world.version(again))
        with world.committed(execute=True):
            settle_validations(world.env)

    assert world.version(other).status == "active"
    assert world.default == other


def test_a_version_rolled_back_by_hand_is_not_what_the_same_save_takes(world):
    # Made from today's production and asked for by nobody, yet it was production.
    saved = world.values(**CHANGES["change"])
    with world.committed(execute=True):
        versions.promote_to_production(world.version(world.base))
    HarnessAgentVersionRuntime.objects.filter(agent_version_id=saved).update(
        agent_payload={
            **versions._side_row(saved).agent_payload,
            "requested_by_environments": [],
        }
    )

    again = world.values(**CHANGES["change"])

    assert again != saved
    assert world.version(again).status == "active"


def test_a_second_click_takes_the_version_the_first_click_made(world):
    with world.committed(execute=True):
        first = _set(world.client, world.agent, **CHANGES["change"])
        second = _set(world.client, world.agent, **CHANGES["change"])

    assert second["version"]["id"] == first["version"]["id"]
    assert second["created"] is False

    world.check(first["version"]["id"])

    assert world.version(first["version"]["id"]).status == "active"


@pytest.mark.parametrize("check", ["failed", "discarded"])
def test_a_second_click_on_a_production_set_aside_takes_the_first_clicks_version(
    world, check
):
    HarnessAgentVersionRuntime.objects.filter(agent_version_id=world.base).update(
        preflight_status=check
    )

    with world.committed(execute=True):
        first = _set(world.client, world.agent, **CHANGES["change"])
        second = _set(world.client, world.agent, **CHANGES["change"])

    assert first["created"] is True
    assert second["created"] is False
    assert second["version"]["id"] == first["version"]["id"]


def test_the_loser_of_a_race_is_not_what_a_later_save_takes(world):
    with world.committed(execute=True):
        loser = _set(world.client, world.agent, **CHANGES["change"])["version"]["id"]
    other = world.values(secret_values={"DB_URL": "pg://three"})
    assert world.version(other).status == "active"

    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    again = saved["version"]["id"]
    assert saved["created"] is True
    assert again != loser
    world.check(again)

    assert world.version(again).status == "active"
    assert world.default == again
    assert world.open_cards == []


@pytest.mark.parametrize("mark", ["requested_by_environments", "made_for"])
def test_a_match_an_environment_made_is_not_what_a_save_takes(world, mark):
    with world.committed(execute=True):
        made = _set(world.client, world.agent, **CHANGES["change"])["version"]["id"]
    row = HarnessAgentVersionRuntime.objects.filter(agent_version_id=made)
    asked = (
        {"requested_by_environments": [str(world.env.id)]}
        if mark == "requested_by_environments"
        else {"created_for_environment": str(world.env.id)}
    )
    row.update(agent_payload={**row.get().agent_payload, **asked})

    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])

    assert saved["created"] is True
    assert saved["version"]["id"] != made


def _direct(world, env=None, parent=None):
    """The changed value's content, from a caller that asks for a version directly."""
    return versions.create_agent_version(
        world.agent,
        parent=parent or versions.production_of(world.agent.id),
        env=env,
        secret_values={"DB_URL": "pg://two"},
        trigger="manual",
    )


@pytest.mark.parametrize("stays", ["follows", "pinned", "left_behind"])
def test_after_it_production_stands_for_its_content(world, stays):
    earlier = world.values(**CHANGES["change"])
    if stays != "follows":
        _pinned(world.env)
    world.values(secret_values={"DB_URL": "pg://three"})
    again = world.values(**CHANGES["change"])
    if stays == "left_behind":
        _following(world.env)
    default = world.default
    assert default == (again if stays == "follows" else earlier)
    count = AgentVersion.objects.filter(agent_definition=world.agent).count()

    for _ in range(2):
        with world.committed(execute=True):
            made = _direct(world)
        assert str(made.id) == again
        commit = versions._side_row(again).source["commit_sha"]
        with (
            patch(HEAD, return_value=HeadResult("ok", commit)),
            world.committed(execute=True),
        ):
            synced = _change(world.client, world.agent, kind="sync").json()
        assert synced["version"]["id"] == again
    with world.committed(execute=True):
        settle_validations(world.env)

    assert AgentVersion.objects.filter(agent_definition=world.agent).count() == count
    assert world.version(again).status == "active"
    assert world.default == default
    # A pinned environment still on the earlier twin is offered nothing.
    assert world.cards() == []


def test_the_environments_panel_takes_production_not_its_earlier_twin(world):
    _, _, again = _back_and_forth(world)

    with world.committed(execute=True):
        made = _direct(world, env=world.env)

    assert str(made.id) == again
    assert world.default == again


def test_the_environments_panel_moves_it_from_the_earlier_twin_to_production(world):
    earlier = world.values(**CHANGES["change"])
    _pinned(world.env)
    world.values(secret_values={"DB_URL": "pg://three"})
    again = world.values(**CHANGES["change"])
    assert world.default == earlier

    with world.committed(execute=True):
        made = _direct(world, env=world.env)
    with world.committed(execute=True):
        settle_validations(world.env)

    assert str(made.id) == again
    assert world.default == again


def test_a_save_an_environment_asks_for_too_is_not_made_production(world):
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])["version"]["id"]
        made = _direct(world, env=world.env)
    assert str(made.id) == saved

    world.check(saved)

    assert world.version(saved).status == "draft"
    assert world.default == saved


def test_production_stands_for_its_content_where_its_earlier_twin_failed(world):
    with world.committed(execute=True):
        twin = _set(world.client, world.agent, **CHANGES["change"])["version"]["id"]
    world.values(secret_values={"DB_URL": "pg://three"})
    again = world.values(**CHANGES["change"])
    HarnessAgentVersionRuntime.objects.filter(agent_version_id=twin).update(
        preflight_status="failed"
    )

    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])

    assert saved["created"] is False
    assert saved["version"]["id"] == again


def _three_twins(world):
    """Three versions of one content, none of them production now."""
    twins = []
    for other in ("three", "four", "five"):
        twins.append(world.values(**CHANGES["change"]))
        last = world.values(secret_values={"DB_URL": f"pg://{other}"})
    assert len(set(twins)) == 3
    assert world.version(last).status == "active"
    return twins, last


@pytest.mark.parametrize("panel", [False, True])
def test_a_caller_other_than_a_save_takes_the_newest_of_three_twins(world, panel):
    twins, last = _three_twins(world)

    with world.committed(execute=True):
        made = _direct(
            world, env=world.env if panel else None, parent=world.version(last)
        )

    assert str(made.id) == twins[-1]


def test_where_a_save_makes_a_new_version_another_caller_takes_the_match(world):
    _, last = _three_twins(world)
    agents = AgentVersion.objects.filter(agent_definition=world.agent)
    count = agents.count()

    with world.committed(execute=True):
        _direct(world, parent=world.version(last))
    assert agents.count() == count

    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    assert saved["created"] is True
    assert agents.count() == count + 1


def test_with_no_production_the_latest_version_stands_for_its_content(world):
    saved = world.values(**CHANGES["change"])
    AgentVersion.objects.filter(agent_definition=world.agent).update(status="archived")

    with world.committed(execute=True):
        again = _set(world.client, world.agent, **CHANGES["change"])

    assert again["created"] is False
    assert again["version"]["id"] == saved


def test_a_legacy_production_does_not_stand_for_its_content(world):
    # With no values a legacy version has the same identity as one of its own.
    earlier = world.values(remove_names=["DB_URL"])
    other = world.values(secret_values={"DB_URL": "pg://two"})
    again = world.values(remove_names=["DB_URL"])
    with world.committed(execute=True):
        versions.promote_to_production(world.version(earlier))
    HarnessAgentVersionRuntime.objects.filter(agent_version_id=earlier).update(
        preflight_status="legacy"
    )

    with world.committed(execute=True):
        made = versions.create_agent_version(
            world.agent,
            parent=world.version(other),
            env=None,
            remove_names=["DB_URL"],
            trigger="manual",
        )

    assert str(made.id) == again


def test_a_save_whose_match_never_ends_is_refused(world, monkeypatch):
    real = versions._runtime_hash
    world.values(**CHANGES["change"])
    monkeypatch.setattr(versions, "_runtime_hash", lambda row, *, after=None: real(row))

    with pytest.raises(RuntimeError, match="identity repeats"):
        _set(world.client, world.agent, secret_values={"DB_URL": "pg://one"})


def test_code_put_back_with_no_twin_is_offered_as_the_newest_match(world):
    first = world.code()
    commit = versions._side_row(world.base).source["commit_sha"]

    with (
        patch(HEAD, return_value=HeadResult("ok", commit)),
        world.committed(execute=True),
    ):
        back = _change(world.client, world.agent, kind="sync").json()

    assert back["created"] is False
    assert back["version"]["id"] == world.base
    assert world.version(first).status == "active"


def test_a_provider_key_changed_is_in_the_next_code_version(world):
    keys = {"LIVEKIT_URL": "wss://x", "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s"}
    world.values(secret_values=keys)
    older = world.code(production=False)
    world.values(secret_values={"LIVEKIT_API_KEY": "new"})

    newer = world.code(production=False)

    assert newer != older
    assert world.code(production=False) == newer


@pytest.mark.parametrize(
    "body", [CHANGES["change"], {"remove_names": ["NOT_THERE"]}], ids=["same", "none"]
)
def test_saving_todays_values_again_does_nothing(world, body):
    # Pinned to the older version, so there is something to offer it.
    _pinned(world.env)
    version_id = world.values(**CHANGES["change"])
    assert world.default == world.base
    before = HarnessAgentVersionRuntime.objects.get(agent_version_id=version_id)

    with world.committed(execute=True):
        again = _set(world.client, world.agent, **body)

    assert again["created"] is False
    assert again["version"]["id"] == version_id
    assert world.cards() == []
    after = HarnessAgentVersionRuntime.objects.get(agent_version_id=version_id)
    assert after.agent_payload == before.agent_payload
    assert after.preflight_report == before.preflight_report


# --- a rebuild that lands while a change of values waits -------------------------------


def _answered(world, card):
    with (
        patch.object(nudges, "nudge_facts", return_value=dict(card.facts)),
        world.committed(execute=True),
    ):
        assert _answer(world.client, world.env, card, "yes").status_code == 200
    card.refresh_from_db()
    world.env.refresh_from_db()


def _adds_a_name(world, change="add"):
    """Production with a name more or less, whose move to it waits on a check."""
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES[change])
    version_id = saved["version"]["id"]
    _store_reading(world.version(version_id))
    with world.committed(execute=True):
        _preflight(world.version(version_id))
    return version_id


def _moves(world):
    return [
        (move["caller"], move["agent_version_id"])
        for job in running_validations(world.env)
        if (move := job.payload["metadata"].get("validation_move"))
    ]


@pytest.fixture
def landed_under_a_move(world, storage, inline):  # noqa: F811
    """The default's own rebuild landed while a change of values waits on its check."""
    code = world.code()
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    _answered(world, card)
    newer = _adds_a_name(world)
    assert _moves(world) == [("activation", newer)]
    before = str(world.env.environment_version_id)
    with world.committed(execute=True):
        _turn(world.env, card, storage)
    card.refresh_from_db()
    assert card.state == State.APPLIED
    assert world.default == code
    world.env.refresh_from_db()
    assert str(world.env.environment_version_id) != before
    return code, newer, before


def test_a_landed_rebuild_of_the_default_leaves_the_values_move_to_land(
    world, landed_under_a_move
):
    _, newer, _ = landed_under_a_move
    assert _moves(world) == [("activation", newer)]

    with world.committed(execute=True):
        settle_validations(world.env)
    world.reconcile()

    assert world.default == newer
    assert world.open_cards == []


@pytest.mark.parametrize("passed", [True, False])
@pytest.mark.parametrize("ending", ["superseded", "failed"])
def test_where_that_move_is_not_made_the_landing_is_checked(
    world, landed_under_a_move, ending, passed
):
    code, newer, before = landed_under_a_move
    landed = str(world.env.environment_version_id)
    if ending == "superseded":
        # Production moved back by hand meanwhile: the move is no longer wanted.
        AgentVersion.objects.filter(id=newer).update(status="archived")
    [job] = running_validations(world.env)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.FAILED,
        failure={"code": "authoring_runtime_validation_failed", "message": "no"},
    )
    if ending == "superseded":
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.COMPLETED, failure={}
        )
        job.assembled_bundle.state = "ready"
        job.assembled_bundle.object_key = "harness-bundles/one.tar.gz"
        job.assembled_bundle.save()
    with world.committed(execute=True):
        validation.finish_validation(job.id)

    assert _moves(world) == [("land", code)]

    with world.committed(execute=True):
        settle_validations(world.env, passed=passed)

    world.env.refresh_from_db()
    assert str(world.env.environment_version_id) == (landed if passed else before)
    assert world.default == code


def test_where_it_is_made_no_other_check_starts(world, landed_under_a_move):
    _, newer, _ = landed_under_a_move
    with world.committed(execute=True):
        settle_validations(world.env)

    assert world.default == newer
    assert running_validations(world.env) == []


def test_a_move_that_is_tried_again_starts_no_check_of_the_landing(
    world, landed_under_a_move
):
    _, newer, _ = landed_under_a_move
    with (
        patch.object(validation, "complete_move", side_effect=RuntimeError("once")),
        world.committed(execute=True),
    ):
        settle_validations(world.env)
    assert _moves(world) == []

    with world.committed(execute=True):
        validation.finish_unfinished_moves(world.env.id)
        # Checked once more, on what landed.
        settle_validations(world.env)

    assert world.default == newer


def test_a_move_of_more_than_values_starts_no_check_of_the_landing(
    world, landed_under_a_move
):
    [job] = running_validations(world.env)
    job.payload["metadata"]["validation_move"]["quiet"] = False
    job.save()
    landed = world.env.environment_version_id

    with world.committed(execute=True):
        settle_validations(world.env, passed=False)

    # A failed check of the landing would have put it back.
    world.env.refresh_from_db()
    assert world.env.environment_version_id == landed


def test_a_values_move_whose_environment_is_gone_ends(world, landed_under_a_move):
    [job] = running_validations(world.env)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        environment=None, state=HostedHarnessJob.State.FAILED
    )

    with world.committed(execute=True):
        validation.finish_validation(job.id)

    job.refresh_from_db()
    metadata = job.payload["metadata"]
    assert metadata[validation.MOVE_RESULT] == "environment_gone"


def test_another_versions_landed_rebuild_is_not_checked_where_it_is_not_made(
    world, storage, inline
):  # noqa: F811
    world.code(production=False)
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    _answered(world, card)
    newer = _adds_a_name(world)
    with world.committed(execute=True):
        _turn(world.env, card, storage)
    card.refresh_from_db()
    assert card.summary["agent_not_moved"] == "values_changed"
    assert _moves(world) == [("activation", newer)]
    world.env.refresh_from_db()
    landed = world.env.environment_version_id

    with world.committed(execute=True):
        settle_validations(world.env, passed=False)

    world.env.refresh_from_db()
    assert world.env.environment_version_id == landed


def test_another_versions_rebuild_is_checked_while_a_values_move_waits(
    world, storage, inline
):  # noqa: F811
    newer = _adds_a_name(world)
    assert _moves(world) == [("activation", newer)]
    # Made from production, so it has the values that wait.
    code = world.code(production=False)
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    assert str(card.trigger_agent_version_id) == code
    _answered(world, card)
    with world.committed(execute=True):
        _turn(world.env, card, storage)
    assert _moves(world) == [("land", code)]

    with world.committed(execute=True):
        settle_validations(world.env)

    assert world.default == code


def test_a_values_move_waiting_on_another_environment_holds_no_landing(
    world, user, workspace, storage
):
    env = world.env
    other = world.build(user, workspace, storage, "values-other")
    _pinned(other)
    world.env = env
    _adds_a_name(world)

    assert validation.values_move_waiting(env)
    assert not validation.values_move_waiting(other)


def test_a_version_kept_by_hand_is_checked_when_its_rebuild_lands(
    world, storage, inline
):  # noqa: F811
    code = world.code()
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    _answered(world, card)
    _adds_a_name(world)
    with world.committed(execute=True):
        validation.drop_waiting_moves(
            HostedHarnessJob.no_workspace_objects.get(id=world.env.id), code
        )
    assert _moves(world) == []

    with world.committed(execute=True):
        _turn(world.env, card, storage)

    assert _moves(world) == [("land", code)]


def _saved_twice(world, storage, change, **move):
    """The environment was saved again after a change of values' one more check."""
    code = world.code()
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    _answered(world, card)
    newer = _adds_a_name(world, change)
    [job] = running_validations(world.env)
    job.payload["metadata"]["validation_move"].update(revalidated=True, **move)
    job.save()
    with world.committed(execute=True):
        _turn(world.env, card, storage)
    return code, newer


def _cards_of(world, version_id):
    return [state for trigger, state in world.cards() if trigger == version_id]


@pytest.mark.parametrize("change", ["add", "remove"])
def test_saved_twice_while_it_waits_production_is_offered(
    world, storage, inline, change
):  # noqa: F811
    code, newer = _saved_twice(world, storage, change)
    assert _cards_of(world, newer) == []

    with world.committed(execute=True):
        settle_validations(world.env)

    assert world.default == code
    assert _cards_of(world, newer) == [State.PENDING]

    world.reconcile()

    assert _cards_of(world, newer) == [State.PENDING]


def _completes(world):
    """The environment's running work ends completed, its sandbox verified gone."""
    from simulate.models import HostedHarnessAttempt
    from simulate.services.hosted_harness import record_cleanup

    job = HostedHarnessJob.no_workspace_objects.get(id=world.env.id)
    attempt = HostedHarnessAttempt.no_workspace_objects.filter(
        job=job, attempt_number=job.current_attempt_number
    ).first() or HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=job.current_attempt_number,
        token_hash="t",
        fence_hash="f",
        expires_at=timezone.now(),
    )
    attempt.terminal_stage = "completed"
    attempt.save(update_fields=["terminal_stage", "updated_at"])
    done = record_cleanup(
        attempt.id, provider_ref=attempt.provider_ref or "", verified_absent=True
    )
    assert done.state == HostedHarnessJob.State.COMPLETED


@pytest.mark.parametrize("change", ["add", "remove"])
def test_saved_twice_on_a_busy_environment_it_is_offered_at_once(
    world, storage, inline, change
):  # noqa: F811
    code, newer = _saved_twice(world, storage, change)
    with world.committed() as later:
        settle_validations(world.env)
    head = HostedHarnessJob.no_workspace_objects.filter(id=world.env.id)
    head.update(state=HostedHarnessJob.State.RUNNING)
    with world.committed(execute=True):
        for call in later:
            call()
    # Written where the move ended, not left to a reconcile that waits for it to be free.
    assert _cards_of(world, newer) == [State.PENDING]

    with world.committed(execute=True):
        _completes(world)

    assert world.default == code
    assert _cards_of(world, newer) == [State.PENDING]


@pytest.mark.parametrize("state", [State.ANSWERED_NO, State.FAILED, State.NO_CHANGE])
def test_saved_twice_a_card_that_stands_is_not_raised_again(
    world, storage, inline, state
):  # noqa: F811
    _, newer = _saved_twice(world, storage, "add")
    applied = HarnessNudge.no_workspace_objects.get(
        job=world.env, target=HarnessNudge.Target.ENVIRONMENT
    )
    HarnessNudge.no_workspace_objects.create(
        job=world.env,
        organization=applied.organization,
        workspace=applied.workspace,
        target=applied.target,
        state=state,
        facts=applied.facts,
        trigger_agent_version_id=newer,
        base_agent_version_id=applied.trigger_agent_version_id,
    )

    with world.committed(execute=True):
        settle_validations(world.env)
    world.reconcile()

    assert _cards_of(world, newer) == [state]


def test_saved_twice_a_version_no_longer_production_is_not_offered(
    world, storage, inline
):  # noqa: F811
    code, newer = _saved_twice(world, storage, "add")
    AgentVersion.objects.filter(id=newer).update(status="archived")
    AgentVersion.objects.filter(id=code).update(status="active")

    with world.committed(execute=True):
        settle_validations(world.env)
    world.reconcile()

    assert world.default == code
    assert _cards_of(world, newer) == []


@pytest.mark.parametrize("since", ["the start", "the save"])
def test_saved_twice_a_move_of_more_than_values_is_not_offered(
    world, storage, inline, since
):  # noqa: F811
    if since == "the start":
        _, newer = _saved_twice(world, storage, "add", quiet=False)
    else:
        _, newer = _saved_twice(world, storage, "add")
        [job] = running_validations(world.env)
        job.payload["metadata"]["validation_move"]["quiet"] = False
        job.save()

    with world.committed(execute=True):
        settle_validations(world.env)
    world.reconcile()

    assert _cards_of(world, newer) == []


def _waits(world, *, settled=False, **move):
    """A built environment with no card, and a change of values that waits for it:
    while its check runs, or (``settled``) after it, its move not made yet."""
    kept = world.code()
    world.built_with(kept)
    HarnessNudge.no_workspace_objects.filter(job=world.env).delete()
    newer = _adds_a_name(world)
    [job] = running_validations(world.env)
    job.payload["metadata"]["validation_move"].update(move)
    job.save()
    if settled:
        with (
            patch.object(validation, "_finish_move"),
            world.committed(execute=True),
        ):
            settle_validations(world.env)
    return kept, newer


def _by_hand(world, version_id, how="pick"):
    if how == "make":
        versions.make_default(world.version(version_id), world.env, user=None)
        return
    moved = world.client.post(
        f"{BASE}/{world.env.id}/versions/agent/{version_id}/default/",
        {"expected_default_id": world.default},
        format="json",
    )
    assert moved.status_code in (200, 202), moved.content


@pytest.mark.parametrize("settled", [False, True])
@pytest.mark.parametrize("how", ["pick", "make"])
def test_kept_by_hand_while_it_waits_production_is_offered(world, how, settled):
    kept, newer = _waits(world, settled=settled)

    with world.committed(execute=True):
        _by_hand(world, kept, how)
    assert _cards_of(world, newer) == [State.PENDING]

    with world.committed(execute=True):
        settle_validations(world.env)
        validation.finish_unfinished_moves(world.env.id)

    assert world.default == kept
    assert _cards_of(world, newer) == [State.PENDING]


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_kept_by_hand_it_moves_with_the_next_change_and_the_card_goes(world, change):
    kept, newer = _waits(world)
    with world.committed(execute=True):
        _by_hand(world, kept)
    assert _cards_of(world, newer) == [State.PENDING]

    later = world.values(
        **{
            "change": {"secret_values": {"DB_URL": "pg://nine"}},
            "add": {"secret_values": {"OTHER": "other"}},
            "remove": {"remove_names": ["MORE"]},
        }[change]
    )

    assert world.default == later
    assert world.open_cards == []


@pytest.mark.parametrize("settled", [False, True])
def test_kept_by_hand_then_production_picked_only_its_own_card_is_open(world, settled):
    kept, newer = _waits(world, settled=settled)
    with world.committed(execute=True):
        _by_hand(world, kept)
    assert _cards_of(world, newer) == [State.PENDING]

    with world.committed(execute=True):
        _by_hand(world, newer)
    with world.committed(execute=True):
        settle_validations(world.env)

    assert world.default == newer
    card = HarnessNudge.no_workspace_objects.get(job=world.env, state=State.PENDING)
    assert str(card.trigger_agent_version_id) == newer
    assert card.facts["agent_default_moved"] is True


def test_a_newer_move_dropped_by_the_landings_check_is_offered(
    world, landed_under_a_move
):
    code, newer, _ = landed_under_a_move
    [first] = running_validations(world.env)
    # Saved while the first move is being made, so that one is not dropped for it.
    with patch.object(validation, "drop_waiting_moves"):
        with world.committed(execute=True):
            saved = _set(world.client, world.agent, secret_values={"OTHER": "other"})
        newest = saved["version"]["id"]
        _store_reading(world.version(newest))
        with world.committed(execute=True):
            _preflight(world.version(newest))
    assert sorted(_moves(world)) == sorted(
        [("activation", newer), ("activation", newest)]
    )

    HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
        state=HostedHarnessJob.State.FAILED,
        failure={"code": "authoring_runtime_validation_failed", "message": "no"},
    )
    with world.committed(execute=True):
        validation.finish_validation(first.id)

    assert _moves(world) == [("land", code)]
    assert world.default == code
    assert _cards_of(world, newest) == [State.PENDING]


@pytest.mark.parametrize("settled", [False, True])
def test_kept_by_hand_on_a_busy_environment_it_is_offered_at_once(world, settled):
    kept, newer = _waits(world, settled=settled)
    # Busy before the move ends, so the card cannot wait for it to be free.
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        state=HostedHarnessJob.State.RUNNING
    )
    with world.committed(execute=True):
        _by_hand(world, kept, "make")
    assert _cards_of(world, newer) == [State.PENDING]

    with world.committed(execute=True):
        _completes(world)

    assert world.default == kept
    assert _cards_of(world, newer) == [State.PENDING]


def _card(world, trigger, state, *, base=None, facts=None, answered_at=None):
    return HarnessNudge.no_workspace_objects.create(
        job=world.env,
        organization=world.env.organization,
        workspace=world.env.workspace,
        target=HarnessNudge.Target.ENVIRONMENT,
        state=state,
        facts=facts or {},
        trigger_agent_version_id=trigger,
        base_agent_version_id=base,
        base_environment_version_id=world.env.environment_version_id,
        answered_at=answered_at,
    )


def _not_written_where_it_ends(path):
    # On the reconcile's path, the card is left to the reconcile scheduled at the end.
    return (
        patch.object(nudges, "offer_quietly") if path == "reconcile" else nullcontext()
    )


@pytest.mark.parametrize("path", ["writer", "reconcile"])
@pytest.mark.parametrize("before", [True, False])
def test_kept_by_hand_a_no_stops_the_card_only_if_given_after_the_move_was_asked(
    world, before, path
):
    kept, newer = _waits(world)
    asked = datetime.fromisoformat(versions._requested_at(newer)[str(world.env.id)])
    _card(
        world,
        newer,
        State.ANSWERED_NO,
        base=kept,
        answered_at=asked + timedelta(minutes=-1 if before else 1),
    )

    with _not_written_where_it_ends(path), world.committed(execute=True):
        _by_hand(world, kept)
    world.reconcile()

    assert world.default == kept
    expected = [State.ANSWERED_NO, State.PENDING] if before else [State.ANSWERED_NO]
    assert sorted(_cards_of(world, newer)) == sorted(expected)


@pytest.mark.parametrize("path", ["writer", "reconcile"])
def test_an_older_no_stands_where_the_environment_never_asked_for_the_version(
    world, path
):
    # Pinned, or a follower the move only offered: no request of its own is recorded.
    kept, newer = _waits(world)
    _card(
        world,
        newer,
        State.ANSWERED_NO,
        base=kept,
        answered_at=timezone.now() - timedelta(days=1),
    )
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version_id=newer)
    runtime.agent_payload = {**runtime.agent_payload, "requested_at": {}}
    runtime.save(update_fields=["agent_payload"])

    with _not_written_where_it_ends(path), world.committed(execute=True):
        _by_hand(world, kept)
    world.reconcile()

    assert _cards_of(world, newer) == [State.ANSWERED_NO]


def test_after_a_quiet_move_an_older_no_on_the_version_itself_stops_no_card(world):
    # The quiet raise reads earlier versions' answers too; a No on the moved version
    # itself, given before its latest request, still does not stand.
    code = world.code()
    moved = world.values(**CHANGES["change"])
    assert world.default == moved
    assert versions.moved_quietly(world.env, moved)
    HarnessNudge.no_workspace_objects.filter(job=world.env).delete()
    asked = datetime.fromisoformat(versions._requested_at(moved)[str(world.env.id)])
    _card(
        world,
        moved,
        State.ANSWERED_NO,
        base=code,
        facts={"agent_default_moved": True},
        answered_at=asked - timedelta(days=1),
    )

    with world.committed(execute=True):
        nudges.raise_environment_nudge(world.env.id, moved, default_moved=True)

    assert sorted(_cards_of(world, moved)) == sorted([State.ANSWERED_NO, State.PENDING])


@pytest.mark.parametrize(
    "state", [HostedHarnessJob.State.FAILED, HostedHarnessJob.State.CANCELED]
)
def test_kept_by_hand_on_an_environment_that_ended_badly_it_is_offered_at_once(
    world, state
):
    # Nothing completes such an environment by itself, so a reconcile would never come.
    kept, newer = _waits(world)
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(state=state)
    with world.committed(execute=True):
        _by_hand(world, kept, "make")
    world.reconcile()

    assert world.default == kept
    assert _cards_of(world, newer) == [State.PENDING]


def _check_fails(world):
    """The move's running check fails, by no one's hand."""
    [job] = running_validations(world.env)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.FAILED,
        failure={"code": "authoring_runtime_validation_failed", "message": "no"},
    )
    return job


@pytest.mark.parametrize(
    "state", [HostedHarnessJob.State.RUNNING, HostedHarnessJob.State.FAILED]
)
def test_a_check_that_fails_on_a_busy_environment_offers_production_at_once(
    world, state
):
    kept, newer = _waits(world)
    job = _check_fails(world)
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(state=state)
    with world.committed(execute=True):
        validation.finish_validation(job.id)

    assert world.default == kept
    assert _cards_of(world, newer) == [State.PENDING]


def test_turned_down_on_a_busy_environment_production_is_offered_at_once(world):
    kept = world.code()
    world.built_with(kept)
    HarnessNudge.no_workspace_objects.filter(job=world.env).delete()
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        state=HostedHarnessJob.State.RUNNING
    )
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["add"])
    newer = saved["version"]["id"]
    _store_reading(world.version(newer))
    with world.committed(execute=True):
        _preflight(world.version(newer))
    # Kept by hand after the move was asked for; still busy when it is tried again.
    with world.committed(execute=True):
        _by_hand(world, kept, "make")
    with world.committed():
        versions._activate(
            world.version(newer),
            [world.env.id],
            by_production=[world.env.id],
            quiet=[world.env.id],
        )

    assert world.default == kept
    assert _cards_of(world, newer) == [State.PENDING]


def test_a_failed_check_locks_the_environment_before_the_versions_row(world):
    # In the order a hand pick takes them, so the two cannot wait on each other.
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    _, newer = _waits(world)
    job = _check_fails(world)
    with CaptureQueriesContext(connection) as seen, world.committed():
        validation.finish_validation(job.id)

    def first_lock(model, column, row_id):
        where = (
            f'"{model._meta.db_table}"."{column}" = \'{uuid.UUID(str(row_id)).hex}\''
        )
        return next(
            index
            for index, query in enumerate(seen.captured_queries)
            if "FOR UPDATE" in query["sql"] and where in query["sql"]
        )

    environment = first_lock(HostedHarnessJob, "id", world.env.id)
    assert environment < first_lock(
        HarnessAgentVersionRuntime, "agent_version_id", newer
    )


def test_a_failed_check_offers_production_only_where_its_move_waits_or_was_left(world):
    kept, newer = _waits(world)
    # As on an environment production's move never reached: nothing recorded there.
    with (
        patch(
            "simulate.services.harness_versioning.read._activation_outcome",
            return_value=None,
        ),
        world.committed(),
    ):
        validation._offer_production(world.env, world.version(kept))

    assert _cards_of(world, newer) == []


def test_an_environment_being_deleted_is_offered_nothing(world):
    _, newer = _waits(world)
    job = _check_fails(world)
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        state=HostedHarnessJob.State.RUNNING,
        cancel_reason="environment_deleted",
        cancel_requested_at=timezone.now(),
    )
    with world.committed():
        validation.finish_validation(job.id)

    assert _cards_of(world, newer) == []


def test_a_legacy_base_whose_source_differs_here_is_left_to_the_reconcile(world):
    kept, newer = _waits(world)
    HarnessAgentVersionRuntime.objects.filter(agent_version_id=kept).update(
        preflight_status="legacy"
    )
    world.env.refresh_from_db()
    effective = [nudges._effective(world.env, world.version(v)) for v in (kept, newer)]
    assert nudges._source(*effective)["changed"]

    with (
        patch.object(nudges, "_github_files") as github,
        patch.object(nudges, "_archive_files") as archive,
        world.committed(),
    ):
        _by_hand(world, kept)

    # No file is read while the environment is locked; the reconcile reads them.
    assert not github.called and not archive.called
    assert _cards_of(world, newer) == []


def test_a_card_that_cannot_be_written_leaves_the_move_made(world, caplog):
    kept, newer = _waits(world)
    with (
        patch.object(nudges, "diff_facts", side_effect=RuntimeError("no")),
        world.committed(),
    ):
        _by_hand(world, kept)

    assert world.default == kept
    assert _cards_of(world, newer) == []
    assert "harness_quiet_offer_failed" in caplog.text


def _dropped_with_no_card(world):
    """Kept by hand while a quiet move waited: the move is dropped, no card written."""
    kept, newer = _waits(world)
    with patch.object(nudges, "offer_quietly"), world.committed():
        _by_hand(world, kept)
    world.env.refresh_from_db()
    return kept, newer


def _refused(world, kept, newer, why):
    head = HostedHarnessJob.no_workspace_objects.filter(id=world.env.id)
    if why == "pinned":
        # As the move's end records it where the environment was pinned meanwhile.
        _pinned(world.env)
        versions._record_activation(newer, {str(world.env.id): "pinned"})
    elif why == "no_environment_version":
        head.update(environment_version=None)
    elif why == "being_deleted":
        head.update(
            state=HostedHarnessJob.State.RUNNING,
            cancel_reason="environment_deleted",
            cancel_requested_at=timezone.now(),
        )
    elif why == "already_on_it":
        head.update(agent_version_id=newer)
        world.built_with(newer)
    elif why == "superseded":
        # A newer version of the agent is offered already.
        later = world.agent.create_version(
            description="later",
            commit_message="later",
            version_number=world.version(newer).version_number + 1,
        )
        _card(
            world,
            later.id,
            State.PENDING,
            base=kept,
            facts={"agent_default_moved": False},
        )
    elif why.startswith("left_behind"):
        # Production's move left the environment behind; offered only while the
        # version is still production.
        versions._record_activation(newer, {str(world.env.id): "pair_failed"})
        if why == "left_behind_not_production":
            AgentVersion._base_manager.filter(id=newer).update(
                status=AgentVersion.StatusChoices.ARCHIVED
            )
    elif why.startswith("card_"):
        _card(world, newer, why[5:], base=kept, answered_at=timezone.now())
    world.env.refresh_from_db()


_STANDING = [
    State.PENDING,
    State.ANSWERED_NO,
    State.QUEUED,
    State.RUNNING,
    State.APPLIED,
    State.NO_CHANGE,
    State.FAILED,
]


@pytest.mark.parametrize("who", ["writer", "reconcile"])
@pytest.mark.parametrize(
    "why",
    [
        "none",
        "cards_off",
        "no_environment_version",
        "pinned",
        "being_deleted",
        "already_on_it",
        "superseded",
        "left_behind_production",
        "left_behind_not_production",
        *(f"card_{state}" for state in _STANDING),
    ],
)
def test_the_writer_refuses_every_card_the_reconcile_refuses(world, who, why):
    # A table, so the two cannot drift: each row is refused by both, or by neither.
    kept, newer = _dropped_with_no_card(world)
    _refused(world, kept, newer, why)
    before = _cards_of(world, newer).count(State.PENDING)

    with (
        patch.object(nudges, "nudges_enabled", return_value=why != "cards_off"),
        world.committed(execute=True),
    ):
        if who == "writer":
            outcome = {"pinned": "pinned"}.get(why, "not_requested")
            if why.startswith("left_behind"):
                outcome = "pair_failed"
            nudges.offer_quietly(world.env.id, newer, outcome=outcome)
        else:
            nudges.reconcile_environment_nudges(world.env.id)

    offered = why in ("none", "left_behind_production")
    assert _cards_of(world, newer).count(State.PENDING) == before + offered


def _snapshot(world):
    return list(
        HarnessNudge.no_workspace_objects.filter(job=world.env)
        .order_by("id")
        .values_list(
            "id",
            "state",
            "facts",
            "trigger_agent_version_id",
            "base_agent_version_id",
            "base_environment_version_id",
        )
    )


@pytest.mark.parametrize(
    "ending",
    [
        "kept_by_hand",
        "kept_by_hand_busy",
        "kept_by_hand_failed",
        "saved_twice",
        "check_failed",
        "turned_down",
    ],
)
def test_after_the_card_is_written_one_reconcile_changes_nothing(
    world, storage, inline, ending
):
    head = HostedHarnessJob.no_workspace_objects.filter(id=world.env.id)
    if ending == "saved_twice":
        _, newer = _saved_twice(world, storage, "add")
        with world.committed():
            settle_validations(world.env)
    elif ending == "turned_down":
        kept = world.code()
        world.built_with(kept)
        HarnessNudge.no_workspace_objects.filter(job=world.env).delete()
        head.update(state=HostedHarnessJob.State.RUNNING)
        with world.committed(execute=True):
            saved = _set(world.client, world.agent, **CHANGES["add"])
        newer = saved["version"]["id"]
        _store_reading(world.version(newer))
        with world.committed(execute=True):
            _preflight(world.version(newer))
        head.update(state=HostedHarnessJob.State.COMPLETED)
        with world.committed(execute=True):
            _by_hand(world, kept, "make")
        with world.committed():
            versions._activate(
                world.version(newer),
                [world.env.id],
                by_production=[world.env.id],
                quiet=[world.env.id],
            )
    else:
        kept, newer = _waits(world)
        if ending == "check_failed":
            job = _check_fails(world)
            with world.committed():
                validation.finish_validation(job.id)
        else:
            state = {"kept_by_hand_busy": "running", "kept_by_hand_failed": "failed"}
            if ending in state:
                head.update(state=state[ending])
            with world.committed():
                _by_hand(world, kept, "make")
    assert _cards_of(world, newer) == [State.PENDING]
    written = _snapshot(world)

    world.reconcile()

    assert _snapshot(world) == written


@pytest.mark.parametrize("settled", [False, True])
def test_an_older_version_picked_while_it_waits_offers_no_production(world, settled):
    _, newer = _waits(world, settled=settled)

    with world.committed(execute=True):
        _by_hand(world, world.first.id)
    with world.committed(execute=True):
        settle_validations(world.env)
    world.reconcile()

    assert world.default == str(world.first.id)
    assert _cards_of(world, newer) == []


@pytest.mark.parametrize("settled", [False, True])
def test_kept_by_hand_a_move_of_more_than_values_is_not_offered(world, settled):
    kept, newer = _waits(world, settled=settled, quiet=False)

    with world.committed(execute=True):
        _by_hand(world, kept)
    with world.committed(execute=True):
        settle_validations(world.env)
    world.reconcile()

    assert world.default == kept
    assert _cards_of(world, newer) == []


@pytest.mark.parametrize("caller", ["land", "no_change", "hand"])
def test_a_rebuilds_move_that_waited_takes_no_changed_value_back(
    world, older_offer, caller
):
    card, change_value = older_offer
    older = world.version(card.trigger_agent_version_id)
    move = validation.agent_move(caller, world.env, older)
    # The environment is left where it was, so the move's own start still stands.
    with patch.object(versions, "_activate", return_value=[]):
        with world.committed(execute=True):
            saved = _set(world.client, world.agent, **CHANGES["change"])
        newer = saved["version"]["id"]
        world.check(newer)
    assert world.version(newer).status == "active"
    assert world.default == world.base

    outcome = validation.complete_move(
        world.env,
        move,
        pair=(world.env.environment_version_id, world.env.suite_version_id),
    )

    # Picked by hand it is a person's choice.
    assert outcome == ("activated" if caller == "hand" else "superseded")
    assert world.default == (str(older.id) if caller == "hand" else world.base)


# --- what the save says about followers that can't be prepared -------------------------


@pytest.mark.parametrize("change, left", [("add", 1), ("remove", 1), ("change", 0)])
def test_with_preparing_off_the_save_counts_the_followers_left_behind(
    world, change, left
):
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES[change])
    assert saved["followers_to_rebuild"] == left
    version_id = saved["version"]["id"]

    world.check(version_id)

    assert world.version(version_id).status == "active"
    assert world.default == (world.base if left else version_id)


@pytest.mark.parametrize("left_out", ["certify", "pinned", "not_built", "another_kind"])
def test_a_follower_that_is_not_left_behind_is_not_counted(world, left_out):
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = left_out == "certify"
    if left_out == "pinned":
        _pinned(world.env)
    if left_out == "not_built":
        HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
            environment_version=None, suite_version=None
        )
    if left_out == "another_kind":
        with patch(HEAD, return_value=HeadResult("ok", "b" * 40)):
            body = _change(world.client, world.agent, kind="sync").json()
    else:
        body = _set(world.client, world.agent, **CHANGES["add"])

    assert body["followers_to_rebuild"] == 0


def test_with_preparing_off_a_change_from_another_version_counts_no_follower(world):
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    other = world.code(production=False)

    with world.committed(execute=True):
        from_production = _set(world.client, world.agent, **CHANGES["add"])
        from_other = _set(
            world.client, world.agent, source_version_id=other, **CHANGES["add"]
        )

    assert from_production["followers_to_rebuild"] == 1
    assert from_other["created"] is True
    assert from_other["followers_to_rebuild"] == 0
    assert world.version(world.base).status == "active"


LIVEKIT_SERVER = {
    "LIVEKIT_URL": "wss://another.livekit.example",
    "LIVEKIT_API_KEY": "k",
    "LIVEKIT_API_SECRET": "s",
}


@pytest.mark.parametrize(
    "case, becomes_production",
    [("livekit_server", False), ("production_without_side_row", True)],
)
def test_with_preparing_off_followers_are_counted_only_for_a_new_production(
    world, case, becomes_production
):
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    secret_values = {"MORE": "more"}
    if case == "livekit_server":
        _retargeted(world.version(world.base), "livekit")
        secret_values.update(LIVEKIT_SERVER)
    else:
        legacy = world.agent.create_version(
            description="You help.", commit_message="before versions"
        )
        assert versions.make_production(legacy) == "promoted"

    with world.committed(execute=True):
        saved = _set(world.client, world.agent, secret_values=secret_values)
    version_id = saved["version"]["id"]
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=version_id
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    with world.committed(execute=True):
        versions.activate_agent_version(world.version(version_id))

    became = world.version(version_id).status == "active"
    assert became is becomes_production
    assert saved["followers_to_rebuild"] == (1 if became else 0)


# --- a rebuild and the environment's own panel ------------------------------------------


@pytest.mark.parametrize("case", ["missing", "made", "complete"])
def test_a_rebuild_is_refused_only_for_a_value_the_environment_makes(world, case):
    code = world.code()
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    required = ["DB_URL"] if case == "complete" else ["DB_URL", "KEY"]
    HarnessAgentVersionRuntime.objects.filter(agent_version_id=code).update(
        required_variable_names=[] if case == "made" else required
    )
    made = {"DB_URL"} if case == "made" else set()

    with (
        patch.object(versions, "generated_value_names", return_value=made),
        patch.object(nudges, "nudge_facts", return_value=dict(card.facts)),
    ):
        response = _answer(world.client, world.env, card, "yes")

    card.refresh_from_db()
    if case != "made":
        assert response.status_code == 200, response.content
        assert card.state == State.QUEUED
        return
    assert response.status_code == 422, response.content
    assert response.json()["error"] == "value_made_by_environment"
    assert card.state == State.PENDING


def test_a_rebuild_onto_a_version_read_as_a_browser_agent_is_refused(world):
    from simulate.tests.test_agent_setup_service import source_agent

    contract = {"modality": "chat", "environment_needs": ["browser"]}
    world.code(document=source_agent(extension={"contract": contract}))
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)

    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        response = _answer(world.client, world.env, card, "yes")

    card.refresh_from_db()
    assert response.status_code == 409, response.content
    assert response.json()["error"] == "agent_type_unsupported"
    assert card.state == State.PENDING


@pytest.mark.parametrize(
    "surface_meta",
    [
        {"surface_works_by": "page", "browser_local_world": True},
        {
            "surface_works_by": "screen",
            "desktop_environment": {"width": 1280, "height": 800},
            "browser_local_world": False,
        },
    ],
)
def test_a_rebuild_onto_a_browser_agent_is_allowed_with_browser_sandbox(
    world, surface_meta
):
    from simulate.tests.test_agent_setup_service import source_agent

    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        payload={
            **(world.env.payload or {}),
            "metadata": {
                **((world.env.payload or {}).get("metadata") or {}),
                **surface_meta,
            },
        }
    )
    world.env.refresh_from_db()
    contract = {"modality": "chat", "environment_needs": ["browser"]}
    world.code(document=source_agent(extension={"contract": contract}))
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)

    with patch.object(nudges, "nudge_facts", return_value=dict(card.facts)):
        response = _answer(world.client, world.env, card, "yes")

    card.refresh_from_db()
    assert response.status_code == 200, response.content
    assert card.state == State.QUEUED


def _listed(world, card):
    [item] = [one for one in nudges.list_nudges(world.env) if one["id"] == str(card.id)]
    return item["missing_values"]


@pytest.mark.parametrize("state", [State.PENDING, State.FAILED])
def test_a_rebuild_card_names_the_values_its_version_lacks_when_read(world, state):
    code = world.code()
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    card.state = state
    card.save(update_fields=["state"])
    row = HarnessAgentVersionRuntime.objects.filter(agent_version_id=code)
    row.update(required_variable_names=["DB_URL", "KEY", "OTHER"])
    before = dict(card.facts)

    assert _listed(world, card) == ["KEY", "OTHER"]
    listed = world.client.get(
        f"/simulate/api/harness-environments/{world.env.id}/nudges/"
    ).json()
    assert [one["missing_values"] for one in listed] == [["KEY", "OTHER"]]
    # The endpoint sends its own dictionary, so the declared contract is checked here.
    declared = HarnessNudgeSerializer(data=listed[0])
    assert declared.is_valid(), declared.errors
    assert declared.validated_data["missing_values"] == ["KEY", "OTHER"]

    # Nothing of it is stored with the offer, so a value added later clears it.
    card.refresh_from_db()
    assert card.facts == before
    row.update(credential_names=["DB_URL", "KEY", "OTHER"])
    assert _listed(world, card) == []


@pytest.mark.parametrize(
    "case", ["no_list", "none_missing", "legacy", "answered", "no_row"]
)
def test_a_rebuild_card_names_no_missing_value(world, case):
    code = world.code()
    [card] = HarnessNudge.no_workspace_objects.filter(job=world.env)
    fields = {"required_variable_names": ["DB_URL", "KEY"]}
    if case == "no_list":
        fields = {"required_variable_names": None}
    if case == "none_missing":
        fields = {"required_variable_names": ["DB_URL"]}
    if case == "legacy":
        fields["preflight_status"] = "legacy"
    if case == "answered":
        card.state = State.ANSWERED_NO
        card.save(update_fields=["state"])
    HarnessAgentVersionRuntime.objects.filter(agent_version_id=code).update(**fields)
    if case == "no_row":
        with patch.object(versions, "_side_row", return_value=None):
            assert _listed(world, card) == []
        return

    assert _listed(world, card) == []


def test_the_environments_panel_refuses_a_value_the_environment_makes(world):
    before = AgentVersion.objects.filter(agent_definition=world.agent).count()

    with patch.object(versions, "generated_value_names", return_value={"MADE"}):
        with pytest.raises(HostedHarnessError) as refused:
            versions.change_credentials(world.env, secret_values={"MADE": "mine"})

    assert refused.value.code == "value_made_by_environment"
    assert AgentVersion.objects.filter(agent_definition=world.agent).count() == before


# --- nothing internal is an agent setting --------------------------------------------


def test_a_child_takes_none_of_the_marks_of_its_parent(world):
    version_id = world.values(**CHANGES["change"])
    marks = {"requested_quietly", "values_only_production"}
    quiet = HarnessAgentVersionRuntime.objects.get(agent_version_id=version_id)
    assert str(world.env.id) in quiet.agent_payload["requested_quietly"]

    code = world.code(production=False)

    child = HarnessAgentVersionRuntime.objects.get(agent_version_id=code)
    assert not marks & set(child.agent_payload)
    assert nudges._settings(quiet, child) == []
    assert nudges._settings(child, quiet) == []


def test_a_change_of_source_access_is_not_only_values(world):
    version_id = world.values(**CHANGES["change"])
    runtime = HarnessAgentVersionRuntime.objects.get(agent_version_id=version_id)
    base = HarnessAgentVersionRuntime.objects.get(agent_version_id=world.base)
    assert versions.values_only(runtime, base)

    runtime.agent_payload = {
        **runtime.agent_payload,
        "source_access": {"visibility": "private", "installation_id": 7},
    }

    assert not versions.values_only(runtime, base)
