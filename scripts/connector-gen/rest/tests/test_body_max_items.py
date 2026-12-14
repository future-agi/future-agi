"""body.maxItems: an overlay caps an array in the request body by dotted
path (Mailjet's send takes one message per call, so the approval shows the
one email the call sends). Only an array may be capped, by a positive whole
number."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from conftest import edit_overlay, output, run_ok, run_refused, tool

HERE = Path(__file__).resolve().parent
REPO_APPS = HERE.parents[3] / "agentcc-gateway" / "catalog" / "connectors" / "apps"


@pytest.fixture
def mailjet(tmp_path) -> Path:
    """A catalog holding a copy of the repository's Mailjet app."""
    catalog = tmp_path / "catalog"
    shutil.copytree(REPO_APPS / "mailjet", catalog / "apps" / "mailjet")
    return catalog


def _limit(catalog: Path, limits) -> None:
    edit_overlay(
        catalog,
        "mailjet",
        lambda d: tool(d, "send_email")["body"].update(maxItems=limits),
    )


def _body(catalog: Path) -> dict:
    return tool(output(catalog, "mailjet"), "send_email")["inputSchema"]["properties"][
        "body"
    ]


def _objects(schema: dict, at: str = "body"):
    """Every object schema in a body schema, with its path."""
    if "properties" in schema:
        yield at, schema
        for name, sub in schema["properties"].items():
            yield from _objects(sub, f"{at}.{name}")
    if isinstance(schema.get("items"), dict):
        yield from _objects(schema["items"], f"{at}[]")


def test_the_record_sends_one_message_of_closed_objects(mailjet):
    run_ok(mailjet, "--app", "mailjet")
    body = _body(mailjet)
    assert body["properties"]["Messages"]["maxItems"] == 1
    message = body["properties"]["Messages"]["items"]
    assert sorted(message["properties"]) == sorted(
        ["From", "To", "Cc", "Bcc", "ReplyTo", "Subject", "TextPart", "HTMLPart"])  # fmt: skip
    objects = dict(_objects(body))
    assert sorted(objects) == sorted([
        "body", "body.Messages[]", "body.Messages[].From", "body.Messages[].To[]", "body.Messages[].Cc[]",
        "body.Messages[].Bcc[]", "body.Messages[].ReplyTo"])  # fmt: skip
    for at, obj in objects.items():
        assert obj["additionalProperties"] is False, at


def test_an_array_inside_an_array_is_capped_by_its_dotted_path(mailjet):
    _limit(mailjet, {"Messages": 1, "Messages.To": 5})
    run_ok(mailjet, "--app", "mailjet")
    messages = _body(mailjet)["properties"]["Messages"]
    assert messages["maxItems"] == 1
    assert messages["items"]["properties"]["To"]["maxItems"] == 5


@pytest.mark.parametrize("path", ["Messages.Subject", "Messages.From", "SandboxMode"])
def test_a_path_that_is_not_an_array_is_refused(mailjet, path):
    _limit(mailjet, {path: 1})
    err = run_refused(mailjet, "--app", "mailjet")
    assert (
        f"(send_email): body.maxItems names {path}, which is not an array in the request body"
        in err
    )


def test_a_path_the_projection_left_out_is_refused(mailjet):
    _limit(mailjet, {"Messages.Attachments": 1})
    err = run_refused(mailjet, "--app", "mailjet")
    assert (
        "body.maxItems names Messages.Attachments, which is not an array in the request body"
        in err
    )


@pytest.mark.parametrize("limits", [{"Messages": 0}, {"Messages": -1}, {"Messages": True}, {"Messages": "1"},
                                    {"Messages": 1.5}, {}, ["Messages"]])  # fmt: skip
def test_a_cap_that_is_not_a_positive_whole_number_is_refused(mailjet, limits):
    _limit(mailjet, limits)
    err = run_refused(mailjet, "--app", "mailjet")
    assert (
        "body.maxItems: maps 1-16 dotted paths to arrays in the body to a positive whole number of items"
        in err
    )


def test_a_cap_above_the_specs_own_is_refused():
    from restgen.project import limit_items

    problems: list[str] = []
    schema = {
        "type": "object",
        "properties": {"Messages": {"type": "array", "maxItems": 50, "items": {}}},
    }
    limit_items(schema, {"Messages": 51}, problems.append)
    assert problems == [
        "body.maxItems gives Messages 51 items, more than the spec's own maxItems 50"
    ]
    problems.clear()
    limit_items(schema, {"Messages": 1}, problems.append)
    assert problems == [] and schema["properties"]["Messages"]["maxItems"] == 1
