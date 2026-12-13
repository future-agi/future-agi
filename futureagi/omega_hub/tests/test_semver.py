"""Strict SemVer (no leading zeros) at intake, publish, references and the database (`1.0.03`
shared a sort key with `1.0.3`), and migration 0002 on a table that already holds such a row."""

import json
import re
from pathlib import Path

import pytest

from omega_hub import semver
from omega_hub.errors import HubError
from omega_hub.models import Submission, Version
from omega_hub.services import refs
from omega_hub.system_checks import legacy_versions
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import (
    approve_payload,
    entry_files,
    run_checks,
    submit,
    token_client,
)

pytestmark = pytest.mark.django_db

STRICT = ["0.0.0", "1.0.0", "1.10.0", "10.20.30", "999999.0.1"]
LOOSE = [
    "1.0.03",
    "01.0.9",
    "1.00.0",
    "1.0.0000001",
    "1000000.0.0",
    "1.0",
    "1.0.0-rc.1",
    "1.0.0\n",
    " 1.0.0",
    "v1.0.0",
]
CHECKER_RULES = (
    Path(refs.__file__).resolve().parents[2].parent
    / "services"
    / "omega-hub-checker"
    / "src"
    / "registry-rules.mjs"
)


@pytest.mark.parametrize("value", STRICT)
def test_strict_versions_are_accepted(value):
    assert refs.is_semver(value)
    assert re.fullmatch(semver.SQL_REGEX[1:-1], value)


@pytest.mark.parametrize("value", LOOSE)
def test_leading_zeros_and_other_shapes_are_refused(value):
    assert not refs.is_semver(value)
    with pytest.raises(HubError):
        refs.semver_key(value)


def test_sort_keys_are_one_to_one_and_ordered():
    keys = [refs.semver_key(value) for value in ("1.0.9", "1.0.10", "1.2.0", "10.0.0")]
    assert keys == sorted(keys) and len(set(keys)) == 4


def test_a_reference_with_a_leading_zero_is_refused():
    assert refs.parse_ref("future-agi/first-agent@1.0.0") == (
        "future-agi",
        "first-agent",
        "1.0.0",
    )
    assert refs.parse_ref("future-agi/first-agent") == (
        "future-agi",
        "first-agent",
        None,
    )
    for ref in ("future-agi/first-agent@1.0.03", "future-agi/first-agent@01.0.0"):
        with pytest.raises(HubError):
            refs.parse_ref(ref)


def test_the_checker_u1_pattern_is_djangos():
    if not CHECKER_RULES.exists():
        pytest.skip("services/omega-hub-checker not present in this slice")
    source = CHECKER_RULES.read_text(encoding="utf-8")
    assert f'const PART = "{semver.PART}";' in source


def test_intake_refuses_a_hint_version_with_a_leading_zero(world):
    files = entry_files("first-agent", manifest={"version": "1.0.03"})
    response = submit(
        token_client(world.token_a),
        "future-agi",
        files,
        name="first-agent",
        version="1.0.03",
    )
    assert (
        response.status_code == 400
        and response.json()["error"]["code"] == "OMEGA_HUB_INVALID"
    )
    assert "leading zeros" in response.json()["error"]["message"]
    assert not Submission.objects.exists()


def test_publish_refuses_a_loose_version_an_old_checker_passed(world):
    """A report from a checker that predates strict U1 can pass `1.0.03`: approval must not publish it."""
    files = entry_files("first-agent", manifest={"version": "1.0.03"})
    created = submit(
        token_client(world.token_a), "future-agi", files, name="first-agent"
    )
    assert created.status_code == 201, created.content
    _, report, result = run_checks(files)
    assert result["submission"] == "in_review"
    disclosure = json.loads(files["omega.hub.json"])["disclosure"]
    decided = world.b.post(
        f"/omega-hub/v1/review/submissions/{created.json()['id']}/decision",
        approve_payload(report, disclosure=disclosure),
        format="json",
    )
    assert (
        decided.status_code == 400
        and decided.json()["error"]["code"] == "OMEGA_HUB_INVALID"
    )
    assert not Version.objects.exists()
    assert (
        Submission.objects.get(pk=created.json()["id"]).status
        == Submission.Status.IN_REVIEW
    )


def test_the_database_check_is_quiet_on_a_clean_registry(world):
    publish(world, "first-agent")
    assert legacy_versions(databases=["default"]) == []
    assert legacy_versions(databases=None) == []
