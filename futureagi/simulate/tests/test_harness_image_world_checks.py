"""What the image build's checks say, from the harness's own wording to the customer's."""

import pytest

from simulate.services.harness_image_world_checks import (
    CHECK_NAMES,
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
        _, details = public_checks(
            dict.fromkeys(CHECK_NAMES, "passed"),
            {
                PINNED: "live-verified pinned Docker RepoDigest r.example/a@sha256:00",
                RESETS: "live mutate-revert-reset proved deterministic baseline 0a twice",
                RIGHT: "all 6 authored scenarios passed their coded sub-goals via ALK prove()",
                WRONG: "untouched world rejected across all 6 authored scenarios and more",
            },
        )
        assert details == {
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
        _, details = public_checks({check: "failed"}, {check: detail})
        assert details == {check: sentence}

    def test_a_check_that_never_ran_is_not_a_failure(self):
        checks, details = public_checks(
            {PINNED: "failed", RESETS: "failed"},
            {PINNED: "no image", RESETS: "Check did not run."},
        )
        assert checks == {
            PINNED: "failed",
            RESETS: "not_run",
            RIGHT: "not_run",
            WRONG: "not_run",
        }
        assert set(details) == {PINNED}

    def test_older_builds_without_details_still_say_what_passed(self):
        checks, details = public_checks(dict.fromkeys(CHECK_NAMES, "passed"), None)
        assert set(checks.values()) == {"passed"}
        assert details[RIGHT] == "The reference solution passed every scenario."
        assert public_checks(None, None) == (dict.fromkeys(CHECK_NAMES, "not_run"), {})
