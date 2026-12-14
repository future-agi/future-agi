"""What an environment is still offered when a change of values, a check or a rebuild
does not end on production's version."""

# ruff: noqa: F811 - fixtures imported by name

import itertools
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessNudge,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.services import harness_agent_versions as versions
from simulate.services import hosted_harness
from simulate.services.harness_versioning import nudges, rebuild, validation
from simulate.tests import test_harness_versioning_rebuild as rebuild_tests
from simulate.tests.harness_validation import (
    running_validations,
    settle_validations,
)
from simulate.tests.test_agent_values import _set, _store_reading
from simulate.tests.test_agent_values_followers import (  # noqa: F401 - fixtures
    CHANGES,
    State,
    World,
    _adds_a_name,
    _answered,
    _by_hand,
    _cards_of,
    _completes,
    _direct,
    _listed,
    _moves,
    _store,
    _three_twins,
    _with_a_new_tool,
    agent,
    inline,
    landed_under_a_move,
    nudges_and_certify_on,
    started,
    storage,
    world,
)
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _pinned
from simulate.tests.test_harness_nudges import _answer

pytestmark = pytest.mark.django_db

PROMOTE = rebuild_tests.promote_conversation_checkpoint
CANCEL = "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"


@pytest.fixture
def lands(world, storage):
    """Answer an open card yes and land its rebuild; each lands different content."""
    numbers = itertools.count(20)

    def promote(conversation, **options):
        return PROMOTE(conversation, **{**options, "sequence": next(numbers)})

    def land(card, **options):
        _answered(world, card)
        contract = {
            "agent": "support",
            "tools": [
                {"name": "refund_order", "description": f"change {next(numbers)}"}
            ],
        }
        with (
            patch.object(rebuild_tests, "promote_conversation_checkpoint", promote),
            world.committed(execute=True),
        ):
            rebuild_tests._turn(world.env, card, storage, contract=contract, **options)
        card.refresh_from_db()
        world.env.refresh_from_db()
        assert card.state == State.APPLIED

    return land


def _open_card(world):
    return HarnessNudge.no_workspace_objects.get(
        job=world.env,
        target=HarnessNudge.Target.ENVIRONMENT,
        state__in=(State.PENDING, State.FAILED),
    )


def _ends(world, how):
    """Every running check ends: passed, failed, or cancelled before it ended."""
    with world.committed(execute=True):
        if how == "cancel":
            while jobs := running_validations(world.env):
                for job in jobs:
                    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                        state=HostedHarnessJob.State.CANCELED
                    )
                    validation.finish_validation(job.id)
        else:
            settle_validations(world.env, passed=how == "pass")
    world.env.refresh_from_db()


def _production(world):
    return str(versions.production_of(world.agent.id).id)


# --- a landed rebuild that values changed under it ------------------------------------


def _landed_under_new_values(world, lands):
    """Code too big to apply is production and only offered. Its card is answered yes,
    and a value is changed while it builds. Returns production's version then."""
    code = world.code(document=_with_a_new_tool())
    card = _open_card(world)
    assert str(card.trigger_agent_version_id) == code
    made = []

    def save():
        with world.committed(execute=True):
            saved = _set(world.client, world.agent, **CHANGES["change"])
        made.append(saved["version"]["id"])
        _store(made[0], _with_a_new_tool())
        with world.committed(execute=True):
            _preflight(world.version(made[0]))

    lands(card, meanwhile=save)
    assert card.summary["agent_not_moved"] == "values_changed"
    _ends(world, "pass")
    assert (world.default, _production(world)) == (world.base, made[0])
    return made[0]


def _reconciled(world, route):
    if route == "reconcile":
        world.reconcile()
        return
    HostedHarnessJob.no_workspace_objects.filter(id=world.env.id).update(
        state=HostedHarnessJob.State.RUNNING
    )
    with world.committed(execute=True):
        _completes(world)
    world.env.refresh_from_db()


@pytest.mark.parametrize("route", ["reconcile", "completion"])
@pytest.mark.parametrize("answer", ["no", "yes", "left"])
def test_a_landing_refused_for_new_values_leaves_productions_card(
    world, lands, inline, answer, route
):
    newer = _landed_under_new_values(world, lands)

    _reconciled(world, route)

    assert world.open_cards == [(newer, State.PENDING)]
    assert _cards_of(world, world.base) == []

    if answer == "yes":
        lands(_open_card(world))
        _ends(world, "pass")
    if answer == "no":
        response = _answer(world.client, world.env, _open_card(world), "no")
        assert response.status_code == 200
    _reconciled(world, "completion")
    with world.committed(execute=True):
        rebuild.check_nudges(world.env.id)
    world.reconcile()

    assert _cards_of(world, world.base) == []
    if answer == "yes":
        assert world.default == newer == _production(world)
    assert world.open_cards == ([(newer, State.PENDING)] if answer == "left" else [])


def test_with_preparing_off_it_leaves_productions_card_too(world, lands, inline):
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    newer = _landed_under_new_values(world, lands)

    _reconciled(world, "reconcile")
    _reconciled(world, "completion")

    assert world.open_cards == [(newer, State.PENDING)]
    assert _cards_of(world, world.base) == []


def test_a_failed_rebuild_of_production_stands_before_the_defaults_own_card(
    world, lands, inline
):
    newer = _landed_under_new_values(world, lands)
    card = _open_card(world)
    _answered(world, card)
    with world.committed(execute=True):
        rebuild.stop_rebuild(world.env, card.id, user=None)

    _reconciled(world, "reconcile")

    assert world.open_cards == [(newer, State.FAILED)]


def test_a_default_moved_since_the_refused_landing_still_gets_its_own_card(
    world, lands, inline
):
    _landed_under_new_values(world, lands)
    assert _answer(world.client, world.env, _open_card(world), "no").status_code == 200
    with patch.object(nudges, "_start"), world.committed(execute=True):
        _by_hand(world, world.first.id, "make")
    _ends(world, "pass")
    HarnessNudge.no_workspace_objects.filter(
        job=world.env, trigger_agent_version=world.first
    ).delete()
    assert world.default == str(world.first.id)

    world.reconcile()

    assert _cards_of(world, str(world.first.id)) == [State.PENDING]


def test_a_default_made_production_since_the_refused_landing_gets_its_own_card(
    world, lands, inline
):
    _landed_under_new_values(world, lands)
    assert _answer(world.client, world.env, _open_card(world), "no").status_code == 200
    with patch.object(nudges, "_start"), world.committed(execute=True):
        versions.promote_to_production(world.version(world.base))
    assert (world.default, _production(world)) == (world.base, world.base)

    world.reconcile()

    # It was built with the code its default no longer is.
    assert _cards_of(world, world.base) == [State.PENDING]


def test_a_left_over_card_of_an_older_production_is_closed_once_its_default_moved(
    world, lands, inline
):
    code = world.code(production=False, head="c")
    lands(_open_card(world))
    # The landing is still being checked, so the default is what it was built without.
    _reconciled(world, "completion")
    assert world.open_cards == [(world.base, State.PENDING)]
    _ends(world, "pass")
    assert (world.default, _production(world)) == (code, world.base)

    _reconciled(world, "completion")

    assert world.open_cards == []
    assert world.default == code


def test_a_card_of_a_default_since_moved_back_by_hand_is_closed(world, inline):
    code = world.code()
    assert (world.default, world.open_cards) == (code, [(code, State.PENDING)])
    with patch.object(nudges, "_start"), world.committed(execute=True):
        _by_hand(world, world.base, "make")
    _ends(world, "pass")
    assert (world.default, _production(world)) == (world.base, code)

    world.reconcile()

    assert world.open_cards == []
    assert world.default == world.base


@pytest.mark.parametrize("state", [State.PENDING, State.FAILED])
def test_an_open_card_of_an_older_production_holds_back_no_newer_defaults_card(
    world, inline, state
):
    code = world.code(document=_with_a_new_tool())
    card = _open_card(world)
    _answered(world, card)
    with world.committed(execute=True):
        rebuild.stop_rebuild(world.env, card.id, user=None)
    with patch.object(nudges, "_start"):
        newer = world.code(production=False, head="c")
        with world.committed(execute=True):
            _by_hand(world, newer, "make")
        _ends(world, "pass")
    HarnessNudge.no_workspace_objects.filter(
        job=world.env, trigger_agent_version_id=newer
    ).delete()
    HarnessNudge.no_workspace_objects.filter(id=card.id).update(state=state)
    assert (world.default, _production(world)) == (newer, code)
    assert world.open_cards == [(code, state)]

    world.reconcile()

    assert _cards_of(world, newer) == [State.PENDING]


def test_an_offer_with_no_default_moved_fact_is_productions_card_too(
    world, lands, inline
):
    newer = _landed_under_new_values(world, lands)
    card = _open_card(world)
    _answered(world, card)
    with world.committed(execute=True):
        rebuild.stop_rebuild(world.env, card.id, user=None)
    card.refresh_from_db()
    card.facts.pop("agent_default_moved")
    card.save(update_fields=["facts"])
    # Nothing but the open card keeps the default's own away.
    HarnessNudge.no_workspace_objects.exclude(id=card.id).update(summary={})

    world.reconcile()

    assert world.open_cards == [(newer, State.FAILED)]


@pytest.mark.parametrize("how", ["fail", "cancel"])
def test_an_older_offer_is_not_made_again_where_a_newer_ones_check_does_not_pass(
    world, lands, inline, how
):
    older = world.code(production=False)
    newer = world.code(production=False, head="c")
    assert world.open_cards == [(newer, State.PENDING)]
    lands(_open_card(world))

    _ends(world, how)
    world.reconcile()

    assert State.PENDING not in _cards_of(world, older)
    assert world.default == world.base


@pytest.mark.parametrize("route", ["reconcile", "completion"])
def test_a_reconcile_while_productions_rebuild_is_checked_changes_nothing_after_it(
    world, lands, inline, route
):
    newer = _landed_under_new_values(world, lands)
    _reconciled(world, route)
    lands(_open_card(world))

    _reconciled(world, route)
    _ends(world, "pass")
    _reconciled(world, route)

    assert world.default == newer == _production(world)
    assert world.open_cards == []


# --- production's version with no card ------------------------------------------------


@pytest.mark.parametrize("outcome", ["major_change", "unmeasured"])
@pytest.mark.parametrize("production", [True, False])
def test_production_left_behind_with_no_card_is_offered(world, outcome, production):
    code = world.code(document=_with_a_new_tool())
    assert world.default == world.base
    versions._record_activation(code, {str(world.env.id): outcome})
    HarnessNudge.no_workspace_objects.filter(job=world.env).delete()
    if not production:
        with world.committed(execute=True):
            versions.promote_to_production(world.version(world.base))
        HarnessNudge.no_workspace_objects.filter(job=world.env).delete()

    world.reconcile()

    assert _cards_of(world, code) == ([State.PENDING] if production else [])


def test_production_left_behind_that_was_turned_down_is_not_offered_again(world):
    code = world.code(document=_with_a_new_tool())
    response = _answer(world.client, world.env, _open_card(world), "no")
    assert response.status_code == 200

    world.reconcile()

    assert _cards_of(world, code) == [State.ANSWERED_NO]


# --- a check that ends without a move -------------------------------------------------


@pytest.mark.parametrize("how", ["fail", "cancel"])
def test_a_values_move_whose_own_check_does_not_pass_is_offered(world, how):
    newer = _adds_a_name(world)

    _ends(world, how)

    assert world.default == world.base
    assert world.open_cards == [(newer, State.PENDING)]
    outcome = {"fail": "pair_failed", "cancel": "validation_retry"}[how]
    report = versions._side_row(newer).preflight_report
    assert {
        "environment_id": str(world.env.id),
        "outcome": outcome,
    }.items() <= report["activation"][-1].items()

    world.reconcile()

    assert world.open_cards == [(newer, State.PENDING)]


def test_a_check_that_does_not_pass_offers_no_version_but_production(world):
    newer = _adds_a_name(world)
    AgentVersion.objects.filter(id=newer).update(status="archived")
    AgentVersion.objects.filter(id=world.base).update(status="active")

    _ends(world, "fail")
    world.reconcile()

    assert _cards_of(world, newer) == []


@pytest.mark.parametrize("how", ["fail", "cancel"])
@pytest.mark.parametrize("by", ["land", "panel"])
def test_a_values_move_dropped_by_a_check_that_does_not_pass_is_offered(
    world, lands, inline, by, how
):
    newer = _adds_a_name(world)
    if by == "land":
        code = world.code(production=False, head="c")
        assert world.open_cards == [(code, State.PENDING)]
        lands(_open_card(world))
        assert _moves(world) == [("land", code)]
        # While that check runs production is not offered beside it.
        world.reconcile()
        assert _cards_of(world, newer) == []
    else:
        with world.committed(execute=True):
            made = versions.change_credentials(world.env, secret_values={"PANEL": "p"})
        _store_reading(world.version(made.id))
        with world.committed(execute=True):
            _preflight(world.version(made.id))
        assert _moves(world) == [("activation", str(made.id))]

    _ends(world, how)

    assert (world.default, _production(world)) == (world.base, newer)
    assert world.open_cards == [(newer, State.PENDING)]
    world.reconcile()
    assert world.open_cards == [(newer, State.PENDING)]


@pytest.mark.parametrize("how", ["fail", "cancel"])
def test_a_values_move_dropped_by_a_version_picked_by_hand_is_not_offered(world, how):
    newer = _adds_a_name(world)
    code = world.code(production=False, head="c")
    with world.committed(execute=True):
        _by_hand(world, code, "pick")
    assert _moves(world) == [("hand", code)]

    _ends(world, how)
    world.reconcile()

    assert world.default == world.base
    assert _cards_of(world, newer) == []


def test_a_values_move_kept_out_by_hand_has_the_landing_under_it_checked(
    world, landed_under_a_move
):
    code, newer, _ = landed_under_a_move

    with world.committed(execute=True):
        _by_hand(world, code)

    assert _moves(world) == [("land", code)]
    _ends(world, "pass")
    assert world.default == code
    assert HarnessAssembledBundle._base_manager.filter(
        job_id=world.env.id,
        environment_version_id=world.env.environment_version_id,
        agent_version_id=code,
        state=HarnessAssembledBundle.State.READY,
    ).exists()
    assert _cards_of(world, newer) == [State.PENDING]


def test_a_move_kept_out_by_hand_with_no_landing_under_it_starts_no_check(world):
    _adds_a_name(world)

    with world.committed(execute=True):
        _by_hand(world, world.default)

    assert _moves(world) == []


def test_a_pinned_environment_is_offered_code_whose_move_waited(world):
    code = world.code(production=False)
    with world.committed(execute=True):
        versions.promote_to_production(world.version(code))
    assert _moves(world) == [("activation", code)]
    HarnessNudge.no_workspace_objects.filter(job=world.env).delete()
    _pinned(world.env)

    _ends(world, "pass")

    assert world.default == world.base
    assert world.open_cards == [(code, State.PENDING)]


# --- an environment that is gone, or whose cards are off ------------------------------


def _deleted(world):
    with patch(CANCEL), world.committed(execute=True):
        hosted_harness.delete_environment(world.env)
    assert HostedHarnessJob._base_manager.get(id=world.env.id).deleted


def test_a_move_of_a_deleted_environment_is_not_tried_for_ever(world):
    _adds_a_name(world)
    [job] = running_validations(world.env)
    with patch.object(validation, "complete_move", side_effect=RuntimeError("once")):
        _ends(world, "pass")
    _deleted(world)
    rows = HostedHarnessJob._base_manager.filter(id=job.id)
    rows.update(updated_at=timezone.now() - timedelta(minutes=3))
    assert world.env.id in validation.unfinished_moves(limit=200)

    rebuild.check_nudges(world.env.id)

    rows.update(updated_at=timezone.now() - timedelta(minutes=3))
    assert world.env.id not in validation.unfinished_moves(limit=200)


def test_an_environment_being_deleted_is_posted_no_card(world, inline):
    code = world.code()
    card = _open_card(world)
    _answered(world, card)
    world.values(**CHANGES["change"])
    posted = HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation__job=world.env
    )
    before = posted.count()

    _deleted(world)

    assert world.cards() == [(code, State.FAILED)]
    assert posted.count() == before


def test_no_card_is_written_while_cards_are_off(world):
    code = world.code(document=_with_a_new_tool())
    world.settings.HARNESS_VERSIONING_NUDGES_ENABLED = False
    with world.committed(execute=True):
        saved = _set(world.client, world.agent, **CHANGES["change"])
    newer = saved["version"]["id"]
    _store(newer, _with_a_new_tool())
    world.check(newer, read=False)
    assert _production(world) == newer

    assert world.cards() == [(code, State.REPLACED)]

    world.settings.HARNESS_VERSIONING_NUDGES_ENABLED = True
    world.reconcile()

    assert world.open_cards == [(newer, State.PENDING)]


def test_a_reconcile_that_does_not_start_is_started_again(world):
    task = "simulate.tasks.harness_nudges.schedule_reconcile_task"
    with patch(task, side_effect=[RuntimeError("once"), None]) as start:
        with world.committed(execute=True):
            nudges.schedule_reconcile(world.env.id)

    assert start.call_count == 2


# --- values put back, with preparing off ----------------------------------------------


def test_values_put_back_leave_no_open_card_its_answer_refuses(world):
    # Built with the first version, whose bundle was never stored.
    world.built_with(world.first.id)
    draft = world.code(production=False)
    assert world.open_cards == [(draft, State.PENDING)]
    world.settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False

    newer = world.values(**CHANGES["remove"])

    report = versions._side_row(newer).preflight_report["activation"]
    assert [one["outcome"] for one in report] == ["rollback_unavailable"]
    assert world.default == world.base
    assert (draft, State.REPLACED) in world.cards()


# --- which twin another caller takes, and what a card names ---------------------------


@pytest.mark.parametrize("status", ["discarded", "failed"])
def test_a_twin_set_aside_does_not_hide_the_newer_one(world, status):
    twins, last = _three_twins(world)
    rows = HarnessAgentVersionRuntime.no_workspace_objects
    rows.filter(agent_version_id=twins[1]).update(preflight_status=status)

    made = _direct(world, parent=world.version(last))

    assert str(made.id) == twins[-1]


def test_a_save_after_a_twin_set_aside_takes_an_identity_of_its_own(world):
    twins, _ = _three_twins(world)
    rows = HarnessAgentVersionRuntime.no_workspace_objects
    rows.filter(agent_version_id=twins[1]).update(preflight_status="discarded")

    newer = world.values(**CHANGES["change"])

    assert newer not in twins
    assert world.default == newer == _production(world)
    live = rows.filter(agent_definition=world.agent).exclude(
        preflight_status="discarded"
    )
    hashes = [one.hash for one in live]
    assert len(hashes) == len(set(hashes))


def test_the_newest_twin_set_aside_is_not_taken(world):
    twins, last = _three_twins(world)
    rows = HarnessAgentVersionRuntime.no_workspace_objects
    rows.filter(agent_version_id=twins[-1]).update(preflight_status="discarded")

    made = _direct(world, parent=world.version(last))

    assert str(made.id) == twins[1]


def test_the_panels_card_names_the_value_only_production_has(world):
    _adds_a_name(world)
    with world.committed(execute=True):
        made = versions.change_credentials(world.env, secret_values={"PANEL": "p"})
    _store_reading(world.version(made.id))
    with world.committed(execute=True):
        _preflight(world.version(made.id))

    _ends(world, "pass")

    assert world.default == str(made.id)
    card = _open_card(world)
    assert str(card.trigger_agent_version_id) == str(made.id)
    assert _listed(world, card) == ["MORE"]


def test_a_card_names_nothing_of_a_legacy_production(world):
    newer = _adds_a_name(world)
    with world.committed(execute=True):
        made = versions.change_credentials(world.env, secret_values={"PANEL": "p"})
    _store_reading(world.version(made.id))
    with world.committed(execute=True):
        _preflight(world.version(made.id))
    _ends(world, "pass")
    # Its names are an environment's refs, not names of its own.
    HarnessAgentVersionRuntime.objects.filter(agent_version_id=newer).update(
        preflight_status="legacy"
    )

    assert _listed(world, _open_card(world)) == []
