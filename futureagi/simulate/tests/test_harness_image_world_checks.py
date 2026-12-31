"""What the image build's checks say, from the harness's own wording to the customer's."""

import pytest

from simulate.services.harness_image_world_checks import (
    CHECK_NAMES,
    any_check_ran,
    checks_from_refusal,
    public_checks,
)

REFUSED = (
    "Would not seal. container_world_unproved: refusing to seal unproved container world; "
    "failed checks: "
)
PINNED, RESETS, RIGHT, WRONG = CHECK_NAMES


@pytest.mark.unit
class TestChecksFromRefusal:
    def test_names_every_failed_check_and_passes_the_rest(self):
        checks, details = checks_from_refusal(
            f"{REFUSED}{RESETS} (attempt 1 read step get_order failed: bad (id), retry), "
            f"{WRONG} (Late refund: negative controls passed the checks: a, b)"
        )
        assert checks == {
            PINNED: "passed",
            RESETS: "failed",
            RIGHT: "passed",
            WRONG: "failed",
        }
        assert details == {
            RESETS: "attempt 1 read step get_order failed: bad (id), retry",
            WRONG: "Late refund: negative controls passed the checks: a, b",
        }

    def test_leaves_out_the_advice_meant_for_the_builder(self):
        _, details = checks_from_refusal(
            f"{REFUSED}{PINNED} (fixture)\nThis is refusal 3 for the same error. Stop."
        )
        assert details == {PINNED: "fixture"}

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "Would not seal. design_check_files_invalid: drifted",
            f"{REFUSED}incomplete",
        ],
    )
    def test_other_refusals_say_nothing_about_the_checks(self, text):
        assert checks_from_refusal(text) is None


@pytest.mark.unit
class TestPublicChecks:
    def test_passed_checks_read_as_plain_sentences(self):
        shown = public_checks(
            dict.fromkeys(CHECK_NAMES, "passed"),
            {
                PINNED: "live-verified pinned Docker RepoDigest r.example/a@sha256:00",
                RESETS: "live mutate-revert-reset proved deterministic baseline 0a twice",
                RIGHT: "all 6 authored scenarios passed their coded sub-goals via ALK prove()",
                WRONG: "untouched world rejected across all 6 authored scenarios and more",
            },
            building=False,
        )
        assert shown["checks_passed"] == 4
        assert shown["checks_ran"] is True
        assert shown["check_details"] == {
            PINNED: "Started from the pinned digest.",
            RESETS: "Two resets gave the same data.",
            RIGHT: "The reference solution passed all 6 scenarios.",
            WRONG: "Doing nothing failed all 6 scenarios, as it should.",
        }

    @pytest.mark.parametrize(
        ("check", "detail", "sentence"),
        [
            (
                PINNED,
                "live Docker digest verification failed: https://u:p@r.example denied",
                "The pinned digest could not be confirmed.",
            ),
            (
                RESETS,
                "attempt 1 mutating step refund failed: OperationalError('/work/db')",
                "A tool call failed while testing the reset.",
            ),
            (
                RESETS,
                "attempt 1 reset digest aa != baseline bb",
                "A reset did not bring back the same data.",
            ),
            (
                RIGHT,
                "Late refund: not ready (x); Lost parcel: broken checks (y); "
                "Late refund: checks credited call without state effect (z)",
                "The reference solution failed on Late refund and 1 more scenario.",
            ),
            (
                RIGHT,
                "failed loading authored suite from /work/authoring: KeyError",
                "There were no usable scenarios to test with.",
            ),
            (
                WRONG,
                "Late refund: sub-goals vacuously passed on untouched world",
                "A wrong answer passed on Late refund.",
            ),
            (WRONG, "Traceback: token=abc", "A wrong answer was not caught."),
            (WRONG, "", "A wrong answer was not caught."),
        ],
    )
    def test_failed_checks_say_why_without_the_raw_error(self, check, detail, sentence):
        shown = public_checks({check: "failed"}, {check: detail}, building=False)
        assert shown["check_details"] == {check: sentence}

    def test_scenario_names_are_scrubbed_of_secrets_and_paths(self):
        token = "sk-" + "a1" * 12
        name = f"Refund {token} from /work/db/state.sqlite"
        shown = public_checks(
            {RIGHT: "failed"},
            {RIGHT: f"{name}: not ready (x)"},
            building=False,
        )
        sentence = shown["check_details"][RIGHT]
        assert sentence == (
            "The reference solution failed on Refund [REDACTED] from [path]."
        )
        assert token not in sentence
        assert "/work" not in sentence

    def test_a_url_with_credentials_is_never_passed_on(self):
        shown = public_checks(
            {WRONG: "failed"},
            {WRONG: "https://u:p@x/work/db: sub-goals vacuously passed on untouched"},
            building=False,
        )
        sentence = shown["check_details"][WRONG]
        assert "u:p" not in sentence
        assert "/work" not in sentence

    def test_a_long_scenario_name_is_cut_with_an_ellipsis(self):
        name = "Refund " + "very long scenario name " * 5
        shown = public_checks(
            {WRONG: "failed"},
            {WRONG: f"{name.strip()}: negative controls passed (x)"},
            building=False,
        )
        sentence = shown["check_details"][WRONG]
        cut = sentence.removeprefix("A wrong answer passed on ").removesuffix(".")
        assert len(cut) <= 80
        assert cut.endswith("…")
        assert name.startswith(cut.removesuffix("…"))

    def test_checks_that_did_not_run_have_no_sentence(self):
        shown = public_checks(
            {PINNED: "failed", RESETS: "passed"},
            {PINNED: "no image", RESETS: "baseline twice"},
            building=False,
        )
        assert shown["checks"] == {
            PINNED: "failed",
            RESETS: "passed",
            RIGHT: "not_run",
            WRONG: "not_run",
        }
        assert set(shown["check_details"]) == {PINNED, RESETS}
        assert shown["checks_passed"] == 1
        assert shown["checks_ran"] is True

    def test_a_running_build_shows_no_earlier_result(self):
        shown = public_checks(
            {PINNED: "passed", RESETS: "failed"},
            {PINNED: "digest", RESETS: "reset digest aa != baseline bb"},
            building=True,
        )
        assert shown == {
            "checks": dict.fromkeys(CHECK_NAMES, "not_run"),
            "check_details": {},
            "checks_passed": 0,
            "checks_ran": False,
        }

    def test_older_builds_without_details_still_say_what_passed(self):
        shown = public_checks(
            dict.fromkeys(CHECK_NAMES, "passed"), None, building=False
        )
        assert set(shown["checks"].values()) == {"passed"}
        assert shown["check_details"][RIGHT] == (
            "The reference solution passed every scenario."
        )
        assert public_checks(None, None, building=False) == {
            "checks": dict.fromkeys(CHECK_NAMES, "not_run"),
            "check_details": {},
            "checks_passed": 0,
            "checks_ran": False,
        }


@pytest.mark.unit
class TestAnyCheckRan:
    @pytest.mark.parametrize(
        ("checks", "ran"),
        [
            (None, False),
            ({}, False),
            (dict.fromkeys(CHECK_NAMES, "not_run"), False),
            ({PINNED: "passed"}, True),
            ({**dict.fromkeys(CHECK_NAMES, "not_run"), WRONG: "failed"}, True),
        ],
    )
    def test_any_result_counts_as_run(self, checks, ran):
        assert any_check_ran(checks) is ran
