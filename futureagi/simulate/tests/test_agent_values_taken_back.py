"""Whether making a version an environment's default would bring back a value that
production changed or removed since the version was made."""

from types import SimpleNamespace

import pytest

from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.services import harness_agent_versions as versions
from simulate.tests.test_harness_connected_versions import _connect

pytestmark = pytest.mark.django_db


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


def _hold(version, values, *, status):
    AgentVersion.objects.filter(id=version.id).update(status=status)
    HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
        credential_fingerprints=values,
        preflight_status="passed",
    )
    version.refresh_from_db()
    return version


class Line:
    """A version that was production, production today and a draft made from the
    first, each with values of its own."""

    def __init__(self, agent, started, today, held):
        def make(commit, values, status, **made_from):
            return _hold(
                _connect(agent, commit=commit, **made_from),
                values,
                status=status,
            )

        self.started = make("a", started, "archived")
        self.today = make("b", today, "active", parent=self.started)
        self.version = make("c", held, "draft", parent=self.started)

    def back(self, *, policy="follow", default=None):
        environment = SimpleNamespace(
            agent_version_id=(default or self.today).id,
            payload={"metadata": {"agent_policy": policy}},
        )
        return versions.takes_values_back(environment, self.version)


ONE, TWO, THREE = {"A": "one"}, {"A": "two"}, {"A": "three"}


@pytest.mark.parametrize(
    ("started", "today", "held", "back"),
    [
        pytest.param(ONE, TWO, ONE, True, id="changed"),
        pytest.param(ONE, {}, ONE, True, id="removed"),
        pytest.param({}, ONE, {}, True, id="added"),
        pytest.param(ONE, TWO, THREE, True, id="changed-in-both"),
        pytest.param(
            {"A": "one", "B": "x"},
            {"A": "two", "B": "x"},
            {"A": "one", "B": "x"},
            True,
            id="one-of-two",
        ),
        pytest.param(ONE, ONE, ONE, False, id="nothing"),
        pytest.param(ONE, TWO, TWO, False, id="holds-todays"),
        pytest.param(ONE, ONE, TWO, False, id="its-own-new-value"),
        pytest.param(ONE, ONE, {"A": "one", "B": "x"}, False, id="its-own-new-name"),
        pytest.param(ONE, ONE, {}, False, id="removed-by-itself"),
    ],
)
def test_a_version_takes_back_what_production_changed_since_it_was_made(
    agent, started, today, held, back
):
    assert Line(agent, started, today, held).back() is back


def test_a_pinned_environment_may_keep_its_own_defaults_values(agent):
    line = Line(agent, ONE, TWO, ONE)

    assert line.back(policy="pinned", default=line.started) is False
    # A following one has moved on from them.
    assert line.back(policy="follow", default=line.started) is True
    # Nor does being pinned help where its own default holds today's values.
    assert line.back(policy="pinned") is True


def test_the_environments_default_and_production_are_never_refused(agent):
    line = Line(agent, ONE, TWO, ONE)

    assert line.back(default=line.version) is False
    line.version = line.today
    assert line.back(default=line.started) is False


def test_a_version_made_from_a_draft_starts_from_the_production_before_it(agent):
    line = Line(agent, ONE, ONE, TWO)
    line.version = _hold(
        _connect(agent, parent=line.version, commit="d"), THREE, status="draft"
    )

    assert line.back() is False
    _hold(line.today, TWO, status="active")
    assert line.back() is True


def test_a_version_starts_from_the_nearest_production_not_an_older_one(agent):
    # Production today has the older one's value again.
    line = Line(agent, ONE, ONE, TWO)
    between = _hold(
        _connect(agent, parent=line.started, commit="d"), TWO, status="archived"
    )
    line.version = _hold(
        _connect(agent, parent=between, commit="e"), TWO, status="draft"
    )

    assert line.back() is True


@pytest.mark.parametrize(
    ("legacy", "held", "back"),
    [
        pytest.param("version", TWO, True, id="its-own"),
        pytest.param("started", ONE, True, id="its-start"),
        pytest.param("started", TWO, False, id="its-start-but-holds-todays"),
        pytest.param(
            "started", {**TWO, "B": "x"}, True, id="its-start-and-holds-a-name-more"
        ),
        pytest.param("today", ONE, False, id="production"),
    ],
)
def test_where_values_cannot_be_read(agent, legacy, held, back):
    line = Line(agent, TWO, TWO, held)
    HarnessAgentVersionRuntime.objects.filter(
        agent_version=getattr(line, legacy)
    ).update(preflight_status="legacy")

    assert line.back() is back


def test_an_agent_that_is_not_connected_is_as_before(agent):
    line = Line(agent, ONE, TWO, ONE)
    HarnessAgentVersionRuntime.objects.filter(agent_definition=agent).update(
        agent_payload={}
    )

    assert line.back() is False


def test_an_agent_with_no_production_has_nothing_to_take_back(agent):
    line = Line(agent, ONE, TWO, ONE)
    _hold(line.today, TWO, status="draft")

    assert line.back() is False
