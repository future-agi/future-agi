"""The world and the change log: the same twice, put back exactly, taken out again."""

import random

import pytest

from ee.agent_bench.chat import changes, store
from ee.agent_bench.chat import names as words
from ee.agent_bench.chat.tests.conftest import ANCHOR
from ee.agent_bench.chat.world import World, _people, build_world, company_of

NEW_EACH_TIME = {
    "model_hub_rowactivity",
    "accounts_authscoperevision",
    "tracer_eval_task_evals",
}


def content(world):
    rows = [
        (
            type(row).__name__,
            {f.attname: getattr(row, f.attname) for f in row._meta.concrete_fields},
        )
        for row in world.rows
    ]
    return rows, world.spans, world.sessions, world.end_users


def test_one_seed_gives_the_same_world_twice(worlds):
    one, other, third = (build_world(seed, ANCHOR) for seed in (5, 5, 6))
    assert content(one) == content(other)
    assert not {r.pk for r in one.rows} & {r.pk for r in third.rows}
    assert not {s["trace_id"] for s in one.spans} & {s["trace_id"] for s in third.spans}


@pytest.fixture
def guest(worlds, world):
    """Another world that is not there before the test, and not after it."""
    made = build_world(7, ANCHOR)
    store.erase(made.seed)
    yield made
    store.erase(made.seed)
    changes.forget()


def test_a_world_is_stored_the_same_twice_and_leaves_nothing(guest):
    def stored():
        return {
            table: found
            for table, found in changes.fingerprint().items()
            # Numbers and stamps that are new each time: made by triggers of the
            # product, and a table that numbers its rows.
            if table not in NEW_EACH_TIME
        }

    before, traffic_before = changes.fingerprint(), store.fingerprint()
    store.write(guest)
    first, traffic = stored(), store.fingerprint()
    store.erase(guest.seed)
    assert changes.fingerprint() == before
    assert store.fingerprint() == traffic_before
    store.write(build_world(7, ANCHOR))
    assert stored() == first
    assert store.fingerprint() == traffic
    store.erase(guest.seed)
    changes.forget()
    assert changes.fingerprint() == before


def test_no_two_seeds_share_a_name_for_their_company():
    assert len({words.tag_of(seed) for seed in range(20_000)}) == 20_000
    with pytest.raises(ValueError):
        words.tag_of(-1)


def _addresses(seed):
    """Every value that has to be the only one in the database."""
    made = World(seed=seed, anchor=ANCHOR, company=company_of(seed))
    _people(made)
    return [
        value
        for row in made.rows
        for value in (getattr(row, "email", None),)
        if value is not None
    ], made.company["name"]


def test_four_worlds_have_no_address_in_common(worlds):
    dice = random.Random(20261231)
    same_company = 0
    for _ in range(200):
        seeds = dice.sample(range(1, 10_000), 4)
        found = [_addresses(seed) for seed in seeds]
        every = [address for addresses, _ in found for address in addresses]
        assert len(every) == len(set(every)) == 4 * 27, seeds
        names = [name for _, name in found]
        assert len(set(names)) == 4
        same_company += len({name.rsplit(" ", 1)[0] for name in names}) < 4
    # The case that broke it: two of the four are the same company.
    assert same_company > 100


def test_four_worlds_of_one_company_fit_into_one_database(worlds):
    seeds = [s for s in range(20, 200) if "Corvina" in company_of(s)["name"]][:4]
    made = [build_world(seed, ANCHOR) for seed in seeds]
    try:
        for world in made:
            store.erase(world.seed)
            store.write(world)
    finally:
        for world in made:
            store.erase(world.seed)
        changes.forget()


def test_it_looks_like_a_customer(worlds, world):
    """More of everything than a tool shows on one page, twins, long and empty things."""
    known = world.known
    assert len(known["users"]) > 20 and len(known["projects"]) > 20
    assert len(known["datasets"]) > 20 and len(known["prompts"]) > 20
    assert set(known["sandbox_projects"]) & set(known["projects"])
    assert set(known["sandbox_datasets"]) & set(known["datasets"])
    assert known["neighbour"]["project"].name == known["main"].name
    spans = [len(str(span["output"])) for span in world.spans]
    assert max(spans) > 20_000
    assert sum(s["trace_id"] == known["deep"]["trace_id"] for s in world.spans) == 64


@pytest.fixture
def dataset(world):
    return type(world.known["golden"])._base_manager.get(pk=world.known["golden"].pk)


def test_every_change_is_seen_and_put_back(worlds, world, dataset):
    from django.db import connection

    from tracer.models.trace_error_analysis import ErrorClusterTraces

    before, moment = changes.fingerprint(), changes.now()
    dataset.name = "another name"
    dataset.save()
    with connection.cursor() as cursor:  # past Django as well
        cursor.execute(
            "UPDATE model_hub_dataset SET description = 'x' WHERE id = %s", [dataset.pk]
        )
    gone = ErrorClusterTraces._base_manager.filter(
        pk=next(r.pk for r in world.rows if isinstance(r, ErrorClusterTraces))
    )
    gone._raw_delete(gone.db)
    copy = type(dataset)._base_manager.create(
        name="new",
        organization_id=dataset.organization_id,
        workspace_id=dataset.workspace_id,
    )

    found = {change.kind: change for change in changes.since(moment)}
    assert set(found) == {"insert", "update", "delete"}
    assert found["update"].fields["name"] == (
        world.known["golden"].name,
        "another name",
    )
    assert found["update"].fields["description"][1] == "x"  # two writes, one change
    assert str(copy.pk) in found["insert"].key

    assert len(changes.undo(moment)) == 3
    assert changes.fingerprint() == before
    assert changes.since(moment) == []


def test_a_change_that_is_taken_back_is_none(worlds, dataset):
    moment, name = changes.now(), dataset.name
    for value in ("another name", name):
        type(dataset)._base_manager.filter(pk=dataset.pk).update(name=value)
    assert changes.since(moment) == []
    changes.undo(moment)


def test_a_world_that_was_cleared_leaves_the_database_as_it_was(guest):
    from ee.agent_bench.chat.database import Worlds

    before = changes.fingerprint()
    guests = Worlds()
    guests.get(guest.seed, ANCHOR)
    assert changes.fingerprint() != before
    guests.clear()
    assert changes.fingerprint() == before


def test_a_second_run_on_the_same_database_is_refused(worlds):
    from ee.agent_bench.chat import database

    held = list(database._held)
    database._held.clear()
    try:
        with pytest.raises(RuntimeError, match="Another chat benchmark is running"):
            database._hold_alone()
    finally:
        database._held.extend(held)
