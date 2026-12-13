"""The reset row notes that cases share one world whenever the certificate says only one world runs at a time.

The kit certifies concurrent world isolation as ``not_run`` when it was not proved, and as ``not_applicable``,
with a limitation saying the runtime runs one world at a time, when only one world ever runs (asked for one,
held to one by a fixed port, or fallen back to one). Both read "Cases share one world at a time"; an isolation
that is not applicable for any other reason still reads passed.
"""

import pytest

from simulate.services.harness_readiness import evidence as evidence_module

ONE_WORLD = (
    "concurrent world isolation is not applicable because the runtime runs one world at a time; "
    "reset equivalence remains certified"
)
FIXED_PORT = (
    "concurrent world isolation is not applicable because a fixed-port runtime is enforced at "
    "single-world parallelism; reset equivalence remains certified"
)


def _reading(isolation, limitations=(), runtime=None):
    certificate = {"limitations": list(limitations)}
    if runtime is not None:
        certificate["runtime"] = runtime
    return evidence_module._reset(
        evidence_module.Evidence(
            source="pair_certificate",
            checks={"reset_equivalence": "passed", "world_isolation": isolation},
            tools=[],
            actions=[],
            checked_at=None,
            certificate=certificate,
        ),
        None,
    )


def test_the_certificate_field_is_read_whatever_the_limitation_says():
    reading = _reading(
        "not_applicable",
        ("isolation is moot: only a single world is ever live",),
        runtime={"validation_attempts": 1, "one_world_at_a_time": True},
    )

    assert (reading.finding, reading.reason) == (
        "limited",
        "Cases share one world at a time",
    )


def test_a_certificate_without_the_field_is_read_from_its_older_wording():
    reading = _reading(
        "not_applicable", (ONE_WORLD,), runtime={"validation_attempts": 1}
    )

    assert reading.finding == "limited"


@pytest.mark.parametrize(
    "runtime",
    [{"one_world_at_a_time": False}, {"one_world_at_a_time": "yes"}, "garbled"],
)
def test_a_field_that_is_not_true_says_nothing(runtime):
    assert _reading("not_applicable", (), runtime=runtime).finding == "passed"


@pytest.mark.parametrize(
    ("isolation", "limitations"),
    [
        ("not_run", ()),
        ("not_applicable", (ONE_WORLD,)),
        ("not_applicable", (FIXED_PORT,)),
    ],
    ids=["not_run", "one_world", "earlier_fixed_port_wording"],
)
def test_one_world_at_a_time_is_noted(isolation, limitations):
    reading = _reading(isolation, limitations)

    assert (reading.finding, reading.reason_code, reading.reason) == (
        "limited",
        "isolation_not_run",
        "Cases share one world at a time",
    )


@pytest.mark.parametrize(
    ("isolation", "limitations"),
    [
        ("passed", ()),
        ("not_applicable", ()),
        ("not_applicable", ("some other limitation",)),
    ],
    ids=[
        "proved",
        "not_applicable_without_a_reason",
        "not_applicable_for_another_reason",
    ],
)
def test_otherwise_the_reset_reads_passed(isolation, limitations):
    assert _reading(isolation, limitations).finding == "passed"
