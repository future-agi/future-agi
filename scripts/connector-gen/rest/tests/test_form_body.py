"""Form request bodies: an operation whose body is a form (Mailgun's send,
multipart/form-data in its spec) becomes a tool whose `body` input the
runtime sends as application/x-www-form-urlencoded. The overlay may declare
the encoding, the generator picks it when a form is all the operation takes,
and a file part is refused at generate time."""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
from pathlib import Path

import pytest
from conftest import (
    edit_overlay,
    edit_record,
    output,
    provider_dir,
    run_ok,
    run_refused,
    tool,
)

HERE = Path(__file__).resolve().parent
REPO_APPS = HERE.parents[3] / "agentcc-gateway" / "catalog" / "connectors" / "apps"
MAILGUN = "apps/mailgun/providers/futureagi-rest/tools.yaml"
SEND = "POST-v3--domain-name--messages"
REPLY_TO_SOURCE = (
    "https://documentation.mailgun.com/docs/mailgun/api-reference/send/mailgun/messages"
)


@pytest.fixture
def mailgun(tmp_path) -> Path:
    """A catalog holding a copy of the repository's Mailgun app."""
    catalog = tmp_path / "catalog"
    shutil.copytree(REPO_APPS / "mailgun", catalog / "apps" / "mailgun")
    # The tests add their own send tool; the record's, if it has one, goes.
    edit_overlay(
        catalog,
        "mailgun",
        lambda d: d.update(
            tools=[t for t in d["tools"] if t["name"] != "send_message"]
        ),
    )
    return catalog


def _send(**body) -> dict:
    return {
        "name": "send_message",
        "title": "Send a message",
        "description": "Send an email from a domain. Example: domain_name=mg.example.com.",
        "operation": {"operationId": SEND},
        "body": {"description": "The message.", **body},
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "posture": "ask",
    }


def _add_send(catalog: Path, **body) -> None:
    edit_overlay(catalog, "mailgun", lambda d: d["tools"].append(_send(**body)))


def _generated_send(catalog: Path) -> dict:
    return tool(output(catalog, "mailgun"), "send_message")


FIELDS = ["from", "to", "subject", "text"]


def test_overlay_declares_a_form_body_and_the_tool_records_it(mailgun):
    _add_send(
        mailgun, encoding="form", fields=FIELDS, required=["from", "to", "subject"]
    )
    run_ok(mailgun, "--app", "mailgun")
    schema = _generated_send(mailgun)["inputSchema"]
    assert schema["x-bodyEncoding"] == "form"
    body = schema["properties"]["body"]
    assert sorted(body["properties"]) == sorted(FIELDS)
    assert body["properties"]["to"]["type"] == "array"
    assert body["required"] == ["from", "to", "subject"]
    assert body["additionalProperties"] is False
    assert "body" in schema["required"] and "domain_name" in schema["required"]


def test_a_form_is_picked_when_it_is_all_the_operation_takes(mailgun):
    # Mailgun's messages POST lists only multipart/form-data: no encoding key
    # is needed for the tool to send a form.
    _add_send(mailgun, fields=FIELDS)
    run_ok(mailgun, "--app", "mailgun")
    assert _generated_send(mailgun)["inputSchema"]["x-bodyEncoding"] == "form"


def test_a_file_part_is_refused_at_generate_time(mailgun):
    _add_send(mailgun, encoding="form", fields=FIELDS + ["attachment"])
    err = run_refused(mailgun, "--app", "mailgun")
    assert "body field attachment is a file part" in err
    assert (
        not (provider_dir(mailgun, "mailgun") / "tools.generated.json")
        .read_text()
        .count("send_message")
    )


def test_every_field_of_the_send_form_includes_its_file_parts(mailgun):
    # Without body.fields the whole form is kept, attachment and inline with it.
    _add_send(mailgun)
    err = run_refused(mailgun, "--app", "mailgun")
    assert "body field attachment is a file part" in err
    assert "body field inline is a file part" in err


def test_a_json_encoding_on_a_form_only_operation_is_refused(mailgun):
    _add_send(mailgun, encoding="json", fields=FIELDS)
    err = run_refused(mailgun, "--app", "mailgun")
    assert (
        "(send_message): body.encoding json: the request body is multipart/form-data, not JSON"
        in err
    )


def test_an_unknown_encoding_is_refused(mailgun):
    _add_send(mailgun, encoding="multipart", fields=FIELDS)
    err = run_refused(mailgun, "--app", "mailgun")
    assert "(send_message).body.encoding: must be json or form" in err


def test_a_form_field_name_outside_the_portable_names_must_be_renamed(mailgun):
    _add_send(mailgun, fields=FIELDS + ["o:tag"])
    err = run_refused(mailgun, "--app", "mailgun")
    assert "'o:tag'" in err and "body.rename" in err


def test_renamed_and_added_fields_keep_their_names_on_the_wire(mailgun):
    _add_send(
        mailgun,
        fields=FIELDS + ["html", "o:tag", "o:testmode"],
        required=["from", "to", "subject"],
        requireAny=["text", "html"],
        rename={"o:tag": "tag", "o:testmode": "testmode"},
        add={
            "reply_to": {
                "wireName": "h:Reply-To",
                "type": "string",
                "source": REPLY_TO_SOURCE,
                "description": "The Reply-To address.",
            }
        },  # fmt: skip
    )
    run_ok(mailgun, "--app", "mailgun")
    body = _generated_send(mailgun)["inputSchema"]["properties"]["body"]
    props = body["properties"]
    assert "o:tag" not in props and "o:testmode" not in props
    assert props["tag"]["x-wireName"] == "o:tag" and props["tag"]["type"] == "array"
    assert props["reply_to"] == {
        "type": "string",
        "description": "The Reply-To address.",
        "x-wireName": "h:Reply-To",
    }
    assert body["anyOf"] == [{"required": ["text"]}, {"required": ["html"]}]
    # The spec's o:testmode is a string whose enum is "yes": the tool takes a
    # boolean, and true goes out as yes (false leaves the field out).
    testmode = props["testmode"]
    assert testmode["type"] == "boolean" and "enum" not in testmode
    assert testmode["x-wireName"] == "o:testmode"
    assert testmode["x-formValues"] == {"true": "yes"}


def test_a_yes_no_enum_maps_both_booleans(mailgun):
    _add_send(mailgun, fields=FIELDS + ["o:dkim"], rename={"o:dkim": "dkim"})
    run_ok(mailgun, "--app", "mailgun")
    dkim = _generated_send(mailgun)["inputSchema"]["properties"]["body"]["properties"][
        "dkim"
    ]
    assert dkim["type"] == "boolean" and dkim["x-formValues"] == {
        "true": "yes",
        "false": "no",
    }


def test_an_enum_with_other_values_stays_a_string(mailgun):
    _add_send(
        mailgun, fields=FIELDS + ["o:tracking"], rename={"o:tracking": "tracking"}
    )
    run_ok(mailgun, "--app", "mailgun")
    tracking = _generated_send(mailgun)["inputSchema"]["properties"]["body"][
        "properties"
    ]["tracking"]
    assert (
        tracking["type"] == "string"
        and "htmlonly" in tracking["enum"]
        and "x-formValues" not in tracking
    )


@pytest.mark.parametrize(
    "body, message",
    [
        ({"rename": {"subject": "o:subject"}}, "body.rename gives subject the name 'o:subject'"),
        ({"rename": {"bcc": "blind"}}, "body.rename: bcc is not a kept field"),
        ({"rename": {"to": "subject"}}, "the input name subject is already taken"),
        ({"requireAny": ["text", "amp"]}, "body.requireAny names amp, which is not a field of the body"),
        ({"requireAny": ["text"]}, "body.requireAny: must be a list of 2-16 distinct non-empty strings"),
        ({"add": {"reply_to": {"wireName": "h:Reply-To", "type": "string", "description": "x"}}}, "body.add.reply_to: source is required"),
        ({"add": {"reply_to": {"wireName": "h:Reply-To", "type": "object", "description": "x", "source": REPLY_TO_SOURCE}}},
         "body.add.reply_to.type: must be one of string, integer, number, boolean, array"),
        ({"add": {"subject": {"wireName": "h:Subject", "type": "string", "description": "x", "source": REPLY_TO_SOURCE}}},
         "body.add: the input name subject is already taken"),
        ({"add": {"cc2": {"wireName": "cc", "type": "string", "description": "x", "source": REPLY_TO_SOURCE}}},
         "body.add.cc2: cc is the wire name of a field the spec declares"),
    ],
)  # fmt: skip
def test_form_overlay_mistakes_are_refused(mailgun, body, message):
    _add_send(mailgun, fields=FIELDS + ["cc"], **body)
    err = run_refused(mailgun, "--app", "mailgun")
    assert message in err


def test_rename_and_add_need_a_form_body(app_catalog):
    # A JSON body is sent as the model wrote it, so a wire name would not be
    # honoured: rename and add belong to form bodies only.
    catalog = app_catalog("gmail")
    edit_overlay(
        catalog,
        "gmail",
        lambda d: tool(d, "send_message")["body"].update(rename={"raw": "message"}),
    )
    err = run_refused(catalog)
    assert "(send_message): body.rename and body.add apply to a form body only" in err


def test_a_json_tool_records_no_encoding(app_catalog):
    catalog = app_catalog("gmail")
    run_ok(catalog)
    for t in output(catalog, "gmail")["tools"]:
        assert "x-bodyEncoding" not in t["inputSchema"]


def _both_media_spec() -> dict:
    form = {"type": "object", "properties": {"name": {"type": "string", "description": "Name."},
                                             "labels": {"type": "array", "items": {"type": "string"}, "description": "Labels."}}}  # fmt: skip
    return {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "https://api.mailgun.net"}],
        "paths": {
            "/v3/things": {
                "post": {
                    "operationId": "create-thing",
                    "requestBody": {
                        "required": True,
                        "description": "The thing.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "name": {
                                            "type": "string",
                                            "description": "Name.",
                                        }
                                    },
                                }
                            },
                            "application/x-www-form-urlencoded": {"schema": form},
                        },
                    },  # fmt: skip
                    "responses": {"200": {"description": "ok"}},
                },
            },
            "/v3/things/{id}": {
                "get": {
                    "operationId": "get-thing",
                    "parameters": [
                        {
                            "name": "id",
                            "in": "path",
                            "required": True,
                            "description": "Id.",
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {"200": {"description": "ok"}},
                },
            },
        },
    }


def _with_spec(catalog: Path, spec: dict) -> None:
    raw = json.dumps(spec).encode()
    pdir = provider_dir(catalog, "mailgun")
    for old in (pdir / "fixtures" / "spec").iterdir():
        old.unlink()
    (pdir / "fixtures" / "spec" / "things.json.gz").write_bytes(
        gzip.compress(raw, 9, mtime=0)
    )
    record = pdir.parent / "futureagi-rest.yaml"
    edit_record(
        record,
        lambda d: d["upstream"]["spec"].update(sha256=hashlib.sha256(raw).hexdigest()),
    )

    def overlay(d):
        d["spec"] = "fixtures/spec/things.json.gz"
        d["tools"] = [
            {"name": "get_thing", "description": "Get a thing. Example: id=1.", "operation": {"operationId": "get-thing"},
             "annotations": {"openWorldHint": False}, "posture": "auto"},
            {"name": "create_thing", "description": "Create a thing. Example: name=a.", "operation": {"operationId": "create-thing"},
             "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}, "posture": "ask"},
        ]  # fmt: skip

    edit_overlay(catalog, "mailgun", overlay)
    edit_record(record, lambda d: d["auth"].update(verify={"tool": "get_thing"}))


def test_an_operation_that_takes_json_and_a_form_is_json_unless_the_overlay_says_form(
    mailgun,
):
    _with_spec(mailgun, _both_media_spec())
    run_ok(mailgun, "--app", "mailgun")
    created = _generated_send_named(mailgun, "create_thing")
    assert "x-bodyEncoding" not in created["inputSchema"]
    assert sorted(created["inputSchema"]["properties"]["body"]["properties"]) == [
        "name"
    ]

    edit_overlay(
        mailgun,
        "mailgun",
        lambda d: tool(d, "create_thing").update(body={"encoding": "form"}),
    )
    run_ok(mailgun, "--app", "mailgun")
    created = _generated_send_named(mailgun, "create_thing")
    assert created["inputSchema"]["x-bodyEncoding"] == "form"
    assert sorted(created["inputSchema"]["properties"]["body"]["properties"]) == [
        "labels",
        "name",
    ]


def test_a_form_field_holding_an_object_is_refused(mailgun):
    spec = _both_media_spec()
    form = spec["paths"]["/v3/things"]["post"]["requestBody"]["content"][
        "application/x-www-form-urlencoded"
    ]["schema"]
    form["properties"]["meta"] = {
        "type": "object",
        "description": "Meta.",
        "properties": {"a": {"type": "string"}},
    }
    _with_spec(mailgun, spec)
    edit_overlay(
        mailgun,
        "mailgun",
        lambda d: tool(d, "create_thing").update(body={"encoding": "form"}),
    )
    err = run_refused(mailgun, "--app", "mailgun")
    assert (
        "body field meta is an object; a form field carries text, a number, a boolean or a list of them"
        in err
    )


def test_a_binary_part_named_by_content_media_type_is_refused(mailgun):
    spec = _both_media_spec()
    spec["openapi"] = "3.1.0"
    form = spec["paths"]["/v3/things"]["post"]["requestBody"]["content"][
        "application/x-www-form-urlencoded"
    ]["schema"]
    form["properties"]["photo"] = {
        "type": "string",
        "contentMediaType": "image/png",
        "description": "Photo.",
    }
    _with_spec(mailgun, spec)
    edit_overlay(
        mailgun,
        "mailgun",
        lambda d: tool(d, "create_thing").update(body={"encoding": "form"}),
    )
    err = run_refused(mailgun, "--app", "mailgun")
    assert "body field photo is a file part" in err


def _generated_send_named(catalog: Path, name: str) -> dict:
    return tool(output(catalog, "mailgun"), name)
