"""Excluding scenarios: the whole suite minus a few, read the same by readiness, the
run plan and the run."""

import pytest

from accounts.models import Organization
from simulate.models import HostedHarnessJob
from simulate.services.hosted_harness import (
    HostedHarnessError,
    exclude_from_suite,
    requested_scenario_keys,
)
from simulate.tests.test_harness_affected_scenarios import (
    LOOKUP_KEYS,
    REFUND_KEYS,
    _ten_certified,
)
from simulate.tests.test_harness_readiness import BASE, PRODUCTION_ONLY, _built
from simulate.tests.test_harness_readiness import (  # noqa: F401 - fixture
    scheduled as scheduled,
)
from simulate.tests.test_harness_readiness import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]

SUITE = REFUND_KEYS + LOOKUP_KEYS
# Out of suite order: every answer lists them in suite order.
EXCLUDED = [LOOKUP_KEYS[0], REFUND_KEYS[1]]
REMAINING = [key for key in SUITE if key not in EXCLUDED]
SCOPE = ("suite_total", "excluded", "requested", "running", "held_back")


@pytest.fixture
def launched(monkeypatch):
    """A run is created without a workflow or a usage check."""
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_call_usage",
        lambda *args, **kwargs: None,
    )


@pytest.fixture
def environment(user, workspace, storage, request):
    built = _ten_certified(user, workspace, storage, f"ex-{request.node.name[-40:]}")
    _built(built, contract=PRODUCTION_ONLY)
    return built


def _readiness(auth_client, environment, path="capabilities", **params):
    return auth_client.get(f"{BASE}/{environment.id}/{path}/", params)


def _readiness_post(auth_client, environment, **body):
    return auth_client.post(
        f"{BASE}/{environment.id}/capabilities/", body, format="json"
    )


def _plan(auth_client, environment, **params):
    return auth_client.get(f"{BASE}/{environment.id}/run-plan/", params)


def _run(auth_client, environment, key, **body):
    return auth_client.post(
        f"{BASE}/{environment.id}/run/",
        {"trials": 1, **body},
        format="json",
        HTTP_IDEMPOTENCY_KEY=key,
    )


class TestTheHelper:
    def test_no_exclude_keeps_the_include_and_never_reads_the_suite(self):
        def unread() -> list[str]:
            raise AssertionError("the suite was read")

        assert exclude_from_suite(None, include=["a"], suite=unread) == ["a"]
        assert exclude_from_suite([], include=None, suite=unread) is None

    def test_the_suite_without_the_excluded_in_suite_order(self):
        assert exclude_from_suite(
            ["c", "a"], include=None, suite=lambda: ["a", "b", "c", "d"]
        ) == ["b", "d"]

    @pytest.mark.parametrize(
        ("exclude", "include", "split", "code"),
        [
            (["a"], ["b"], None, "scenario_selection_conflict"),
            (["a"], [], None, "scenario_selection_conflict"),
            (["a"], None, "test", "scenario_selection_conflict"),
            (["a", "a"], None, None, "scenario_selection_duplicate"),
            (["a", "z"], None, None, "scenario_selection_unknown"),
            (["a", "b"], None, None, "scenario_selection_empty"),
        ],
    )
    def test_refusals(self, exclude, include, split, code):
        with pytest.raises(HostedHarnessError) as refused:
            exclude_from_suite(
                exclude, include=include, split=split, suite=lambda: ["a", "b"]
            )

        assert (refused.value.code, refused.value.status_code) == (code, 400)


class TestTheyAgree:
    def test_readiness_reads_the_exclude_as_the_same_include(
        self, auth_client, environment
    ):
        got = _readiness(auth_client, environment, exclude_keys=EXCLUDED)
        posted = _readiness_post(
            auth_client, environment, exclude_scenario_ids=EXCLUDED
        )
        named = _readiness_post(auth_client, environment, scenario_ids=REMAINING)

        assert got.status_code == posted.status_code == named.status_code == 200
        for part in ("selection", "rows"):
            assert got.json()[part] == posted.json()[part] == named.json()[part]
        selection = got.json()["selection"]
        assert (selection["suite_total"], selection["requested"]) == (10, 8)
        assert selection["excluded"]["count"] == 2
        assert selection["excluded"]["keys"] == [REFUND_KEYS[1], LOOKUP_KEYS[0]]

    def test_a_cases_page_reads_the_exclude_as_the_same_include(
        self, auth_client, environment
    ):
        path = "capabilities/cases"
        excluded = _readiness(
            auth_client, environment, path, bucket="blocked", exclude_keys=EXCLUDED
        )
        named = _readiness(
            auth_client, environment, path, bucket="blocked", keys=REMAINING
        )

        assert excluded.status_code == named.status_code == 200, excluded.content
        assert excluded.json() == named.json()
        assert REFUND_KEYS[1] not in [one["key"] for one in excluded.json()["items"]]

    def test_the_plan_reads_the_exclude_as_the_same_include(
        self, auth_client, environment
    ):
        excluded = _plan(
            auth_client, environment, exclude_scenario_keys=",".join(EXCLUDED)
        )
        named = _plan(auth_client, environment, scenario_keys=",".join(REMAINING))
        only_refunds = _plan(
            auth_client, environment, exclude_scenario_keys=",".join(LOOKUP_KEYS)
        )
        refunds = _plan(auth_client, environment, scenario_keys=",".join(REFUND_KEYS))

        assert excluded.status_code == named.status_code == 200, excluded.content
        assert excluded.json() == named.json()
        assert only_refunds.json() == refunds.json()

    def test_the_plan_drops_an_excluded_scenario_from_its_blocked_tools(
        self, auth_client, environment
    ):
        def named(plan):
            return [
                one["key"]
                for entry in plan["blocked_tools"]
                for one in entry["scenarios"]
            ]

        whole = _plan(auth_client, environment).json()
        excluded = _plan(
            auth_client, environment, exclude_scenario_keys=REFUND_KEYS[0]
        ).json()
        only_refunds = _plan(
            auth_client, environment, exclude_scenario_keys=",".join(LOOKUP_KEYS)
        ).json()

        assert named(whole) == REFUND_KEYS, whole
        assert named(excluded) == REFUND_KEYS[1:]
        assert (whole["runnable"], only_refunds["runnable"]) == (True, False)
        assert only_refunds["blocked_code"] == "production_only"

    def test_the_run_persists_and_runs_what_readiness_counted(
        self, auth_client, environment, launched
    ):
        counted = _readiness_post(
            auth_client, environment, exclude_scenario_ids=EXCLUDED
        ).json()["selection"]

        response = _run(
            auth_client, environment, "ex-run", exclude_scenario_ids=EXCLUDED
        )

        assert response.status_code == 202, response.content
        body = response.json()
        run = HostedHarnessJob.no_workspace_objects.get(id=body["job_id"])
        metadata = run.payload["metadata"]
        assert requested_scenario_keys(metadata) == REMAINING
        assert metadata["selected_scenario_keys"] == [
            key for key in REMAINING if key not in REFUND_KEYS
        ]
        assert {name: body["selection"][name] for name in SCOPE} == {
            name: counted[name] for name in SCOPE
        }
        assert body["scenario_count"] == counted["running"] == 5

    def test_a_run_whose_exclude_leaves_only_held_back_cases_is_refused(
        self, auth_client, environment, launched
    ):
        counted = _readiness_post(
            auth_client, environment, exclude_scenario_ids=LOOKUP_KEYS
        ).json()["selection"]

        response = _run(
            auth_client, environment, "ex-blocked", exclude_scenario_ids=LOOKUP_KEYS
        )

        assert counted["running"] == 0
        assert response.status_code == 409, response.content
        assert response.json()["error"] == "all_cases_blocked"

    def test_an_empty_exclude_is_the_whole_suite(
        self, auth_client, environment, launched
    ):
        whole = _readiness(auth_client, environment).json()
        posted = _readiness_post(auth_client, environment, exclude_scenario_ids=[])
        plan = _plan(auth_client, environment, exclude_scenario_keys="")
        run = _run(auth_client, environment, "ex-empty", exclude_scenario_ids=[])

        assert posted.json()["selection"] == whole["selection"]
        assert plan.json() == _plan(auth_client, environment).json()
        assert run.status_code == 202, run.content
        assert run.json()["selection"]["requested"] == len(SUITE)


def _refusals(auth_client, environment, **selection):
    """The three endpoints' answers to one selection, as (status, error)."""
    query = {
        name.replace("scenario_ids", "scenario_keys"): ",".join(value)
        for name, value in selection.items()
        if name != "split"
    }
    if "split" in selection:
        query["split"] = selection["split"]
    answers = [
        _plan(auth_client, environment, **query),
        _run(auth_client, environment, "ex-refused", **selection),
    ]
    if "split" not in selection:
        answers.append(_readiness_post(auth_client, environment, **selection))
    return [(one.status_code, one.json().get("error")) for one in answers]


class TestRefusals:
    @pytest.mark.parametrize(
        ("selection", "code"),
        [
            (
                {"scenario_ids": [SUITE[0]], "exclude_scenario_ids": [SUITE[1]]},
                "scenario_selection_conflict",
            ),
            (
                {"split": "test", "exclude_scenario_ids": [SUITE[1]]},
                "scenario_selection_conflict",
            ),
            (
                {"exclude_scenario_ids": [SUITE[0], "no-such-scenario"]},
                "scenario_selection_unknown",
            ),
            ({"exclude_scenario_ids": SUITE}, "scenario_selection_empty"),
        ],
    )
    def test_each_endpoint_refuses_alike(
        self, auth_client, environment, launched, selection, code
    ):
        answers = _refusals(auth_client, environment, **selection)

        assert answers == [(400, code)] * len(answers)
        assert not HostedHarnessJob.no_workspace_objects.filter(
            environment=environment
        ).exists()

    def test_a_duplicate_is_refused_alike(self, auth_client, environment, launched):
        twice = [SUITE[0], SUITE[0]]
        plan = _plan(auth_client, environment, exclude_scenario_keys=",".join(twice))
        run = _run(auth_client, environment, "ex-twice", exclude_scenario_ids=twice)
        got = _readiness(auth_client, environment, exclude_keys=twice)

        assert [(one.status_code, one.json()["error"]) for one in (plan, run, got)] == [
            (400, "scenario_selection_duplicate")
        ] * 3

    def test_the_readiness_query_refuses_keys_with_an_exclude(
        self, auth_client, environment
    ):
        got = _readiness(
            auth_client, environment, keys=[SUITE[0]], exclude_keys=[SUITE[1]]
        )

        assert got.status_code == 400
        assert got.json()["error"] == "scenario_selection_conflict"

    def test_an_exclude_is_capped_as_an_include_is(self, auth_client, environment):
        many = [f"s-{n}" for n in range(1001)]

        plan = _plan(auth_client, environment, exclude_scenario_keys=",".join(many))
        run = _run(auth_client, environment, "ex-many", exclude_scenario_ids=many)
        posted = _readiness_post(auth_client, environment, exclude_scenario_ids=many)
        got = _readiness(auth_client, environment, exclude_keys=many[:201])

        assert [one.status_code for one in (plan, run, posted, got)] == [400] * 4


class TestTenancy:
    @pytest.mark.parametrize("endpoint", ["plan", "run", "get", "post", "cases"])
    def test_another_organizations_environment_is_not_found(
        self, auth_client, environment, launched, endpoint
    ):
        other = Organization.objects.create(name="Other org for exclude")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            organization=other
        )

        response = {
            "plan": lambda: _plan(
                auth_client, environment, exclude_scenario_keys=SUITE[0]
            ),
            "run": lambda: _run(
                auth_client, environment, "ex-other", exclude_scenario_ids=[SUITE[0]]
            ),
            "get": lambda: _readiness(
                auth_client, environment, exclude_keys=[SUITE[0]]
            ),
            "post": lambda: _readiness_post(
                auth_client, environment, exclude_scenario_ids=[SUITE[0]]
            ),
            "cases": lambda: _readiness(
                auth_client,
                environment,
                "capabilities/cases",
                exclude_keys=[SUITE[0]],
            ),
        }[endpoint]()

        assert response.status_code == 404, response.content
