"""Each attached file's role: a policy, seed records, or evaluator-only, kept in the draft as
`knowledge/roles.json` for the harness to seal. An evaluator-only file is never offered to an actor."""

from __future__ import annotations

import json

import pytest

from simulate.services import harness_actor_rules
from simulate.services.harness_versioning import drafts
from simulate.tests.test_harness_actor_settings import _upload
from simulate.tests.test_harness_actors import BASE, MANAGER, _add, _built
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = pytest.mark.django_db
POLICY = "knowledge/refund policy.md"
ANSWERS = "knowledge/answers.md"
ORDERS = "knowledge/orders.csv"


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    settings.HARNESS_ACTORS_ENABLED = True


def _roles(environment):
    raw = drafts.edit_sides(environment)["environment"].get(
        harness_actor_rules.KNOWLEDGE_ROLES
    )
    return json.loads(raw) if raw else {}


def _set(auth_client, environment, path, role, **extra):
    return auth_client.post(
        f"{BASE}/{environment.id}/files/role/",
        {"path": path, "role": role, **extra},
        format="json",
    )


def test_an_evaluator_only_upload_is_kept_from_every_actor(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "roles-upload")

    upload = _upload(
        auth_client, environment, "answers.md", b"Refund 40.", role="evaluator_only"
    )

    assert upload.status_code == 200, upload.content
    sources = upload.json()["knowledge_sources"]
    assert ANSWERS not in sources["files"]
    assert sources["roles"] == {ANSWERS: "evaluator_only"}
    assert _roles(environment) == {ANSWERS: "evaluator_only"}
    # Giving it to an actor is refused, as any evaluator-only file is.
    reader = {
        **MANAGER,
        "knowledge": [{"kind": "files", "paths": [ANSWERS]}],
    }
    refused = _add(auth_client, environment, reader)
    assert refused.status_code == 400, refused.content


def test_a_role_set_after_attaching_is_kept_and_read_back(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "roles-set")
    assert (
        _upload(auth_client, environment, "orders.csv", b"id\n1\n").status_code == 200
    )

    policy = _set(auth_client, environment, ORDERS, "policy")
    seed = _set(auth_client, environment, ORDERS, "seed_records")

    assert policy.status_code == 200, policy.content
    assert seed.json()["knowledge_sources"]["roles"] == {ORDERS: "seed_records"}
    assert ORDERS in seed.json()["knowledge_sources"]["files"]
    assert _roles(environment) == {ORDERS: "seed_records"}


def test_a_file_an_actor_reads_is_not_made_evaluator_only(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "roles-in-use")
    assert (
        _upload(auth_client, environment, "refund policy.md", b"30 days").status_code
        == 200
    )
    reader = {**MANAGER, "knowledge": [{"kind": "files", "paths": [POLICY]}]}
    assert _add(auth_client, environment, reader).status_code == 200

    refused = _set(auth_client, environment, POLICY, "evaluator_only")

    assert refused.status_code == 409, refused.content
    assert refused.json()["error"] == "file_in_use"
    assert refused.json()["readers"] == [MANAGER["name"]]
    assert _roles(environment) == {}


def test_a_file_role_is_not_served_while_actors_are_off(
    user, workspace, storage, auth_client, settings
):
    settings.HARNESS_ACTORS_ENABLED = False
    environment = _built(user, workspace, "roles-actors-off")

    refused = _set(auth_client, environment, ANSWERS, "policy")

    assert (refused.status_code, refused.json()["error"]) == (404, "actors_disabled")


@pytest.mark.parametrize(
    "path", ["knowledge/missing.md", "contract.json", "knowledge/roles.json"]
)
def test_a_role_for_a_file_the_environment_does_not_attach_is_refused(
    user, workspace, storage, auth_client, path
):
    environment = _built(user, workspace, f"roles-missing-{len(path)}")

    refused = _set(auth_client, environment, path, "policy")

    assert refused.status_code == 404, refused.content
    assert refused.json()["error"] == "file_not_found"


def test_an_unknown_or_unreadable_roles_file_hides_or_ignores_as_the_harness_does():
    files = {
        harness_actor_rules.KNOWLEDGE_ROLES: json.dumps(
            {
                "knowledge/a.md": "secret_thing",
                "../x.md": "policy",
                "knowledge/b.md": "policy",
            }
        ).encode()
    }

    assert harness_actor_rules.file_roles(files) == {
        "knowledge/a.md": "evaluator_only",
        "knowledge/b.md": "policy",
    }
    assert (
        harness_actor_rules.file_roles({harness_actor_rules.KNOWLEDGE_ROLES: b"{no"})
        == {}
    )
    assert "a.md" in harness_actor_rules.actor_rules(files)["evaluator_only"]["files"]


def test_a_role_path_is_read_as_the_harness_spells_it():
    """Surrounding spaces and a leading `./` are not part of the path, on both sides."""
    files = {
        harness_actor_rules.KNOWLEDGE_ROLES: json.dumps(
            {" knowledge/a.md ": "policy", "./knowledge/b.md": "evaluator_only"}
        ).encode()
    }

    assert harness_actor_rules.file_roles(files) == {
        "knowledge/a.md": "policy",
        "knowledge/b.md": "evaluator_only",
    }


def _key_cases():
    import json
    from pathlib import Path

    fixture = Path(__file__).parent / "fixtures" / "knowledge_role_keys.json"
    return [
        (one["key"], one["names"])
        for one in json.loads(fixture.read_text(encoding="utf-8"))["cases"]
    ]


@pytest.mark.parametrize("key, names", _key_cases())
def test_a_roles_key_names_the_file_alk_reads_it_as(key, names):
    """ALK's cases, read with no sealed rule: the platform's copy reads every key as ALK does."""
    from simulate.services.harness_actor_rules import knowledge_role_key

    assert knowledge_role_key(key) == names


def test_a_key_with_an_empty_or_dot_part_names_no_file_with_no_sealed_rule():
    files = {
        harness_actor_rules.KNOWLEDGE_ROLES: json.dumps(
            {
                "knowledge/folder/": "policy",
                "knowledge//x.md": "evaluator_only",
                "knowledge/./y.md": "policy",
                "knowledge/z.md": "policy",
            }
        ).encode()
    }

    roles = harness_actor_rules.knowledge_sources(files, {}, [])["roles"]

    assert roles == {"knowledge/z.md": "policy"}


def _sealed_without_dot_slash(roles: dict[str, str]) -> dict[str, bytes]:
    """Files sealed by a release whose rule keeps a leading `./`, so `./knowledge/...` names no file."""
    sealed = {**harness_actor_rules.KNOWLEDGE_ROLE_KEYS, "drop_prefix": ""}
    return {
        harness_actor_rules.ACTOR_RULES_FILE: json.dumps(
            {"knowledge_roles": sealed}
        ).encode(),
        harness_actor_rules.KNOWLEDGE_ROLES: json.dumps(roles).encode(),
    }


def test_the_roles_shown_and_rewritten_are_read_by_the_sealed_rule():
    from simulate.services.harness_file_roles import with_role

    files = _sealed_without_dot_slash(
        {"./knowledge/a.md": "evaluator_only", "knowledge/b.md": "policy"}
    )
    rules = harness_actor_rules.actor_rules(files)

    shown = harness_actor_rules.knowledge_sources(files, rules, [])["roles"]
    written = with_role(files, "knowledge/c.md", "seed_records")

    assert shown == {"knowledge/b.md": "policy"}
    assert json.loads(written[harness_actor_rules.KNOWLEDGE_ROLES]) == {
        "knowledge/b.md": "policy",
        "knowledge/c.md": "seed_records",
    }


def _sealed_roles_file(name: str, **rule) -> dict[str, bytes]:
    """Files whose sealed rule keeps the roles in ``name``, with one attached file."""
    sealed = {**harness_actor_rules.KNOWLEDGE_ROLE_KEYS, "file": name, **rule}
    return {
        harness_actor_rules.ACTOR_RULES_FILE: json.dumps(
            {"knowledge_roles": sealed}
        ).encode(),
        name: b"{}",
        "knowledge/answers.md": b"the answers",
    }


def test_a_role_is_written_to_the_roles_file_the_release_sealed():
    from simulate.services.harness_file_roles import with_role

    files = _sealed_roles_file("knowledge/access.json")

    written = with_role(files, "knowledge/answers.md", "evaluator_only")
    rules = harness_actor_rules.actor_rules(written)

    assert json.loads(written["knowledge/access.json"]) == {
        "knowledge/answers.md": "evaluator_only"
    }
    assert harness_actor_rules.KNOWLEDGE_ROLES not in written
    # The file leaves what an actor may be given, and so does the roles file itself.
    assert not harness_actor_rules.readable_file("knowledge/answers.md", rules)
    assert not harness_actor_rules.readable_file("knowledge/access.json", rules)


def test_a_role_the_sealed_rule_would_not_read_is_refused():
    from simulate.services.harness_file_roles import with_role
    from simulate.services.hosted_harness import HostedHarnessError

    files = _sealed_roles_file("knowledge/access.json", under="docs/")

    with pytest.raises(HostedHarnessError) as refused:
        with_role(files, "knowledge/answers.md", "evaluator_only")

    assert refused.value.code == "file_role_unreadable"
    assert refused.value.status_code == 409


def test_a_dot_slash_evaluator_only_key_is_hidden_and_the_sealed_rule_is_the_one_applied():
    import json

    from simulate.services.harness_actor_rules import KNOWLEDGE_ROLE_KEYS, actor_rules

    files = {
        "knowledge/roles.json": json.dumps(
            {"./knowledge/answers.md": "evaluator_only"}
        ).encode(),
        "knowledge/answers.md": b"the answers",
    }
    assert "answers.md" in actor_rules(files)["evaluator_only"]["files"]
    # A release that sealed another rule is read by its rule, not the platform's copy.
    sealed = {**KNOWLEDGE_ROLE_KEYS, "drop_prefix": ""}
    files["actor_rules.json"] = json.dumps(
        {"knowledge_roles": sealed, "evaluator_only": {"files": []}}
    ).encode()
    assert "answers.md" not in actor_rules(files)["evaluator_only"]["files"]


def test_the_roles_file_is_never_an_actor_file_and_stays_editable_through_the_roles_api(
    user, workspace, storage, auth_client
):
    """`knowledge/roles.json` names the evaluator-only files: harness metadata, never offered to or given an actor."""
    environment = _built(user, workspace, "roles-file-hidden")
    upload = _upload(
        auth_client, environment, "answers.md", b"Refund 40.", role="evaluator_only"
    )
    assert upload.status_code == 200, upload.content

    listed = auth_client.get(f"{BASE}/{environment.id}/actors/")
    reader = {
        **MANAGER,
        "knowledge": [
            {"kind": "files", "paths": [harness_actor_rules.KNOWLEDGE_ROLES]}
        ],
    }
    given = _add(auth_client, environment, reader)
    named = _upload(auth_client, environment, "roles.json", b"{}")
    assert (
        _upload(auth_client, environment, "refund policy.md", b"30 days").status_code
        == 200
    )
    edited = _set(auth_client, environment, POLICY, "policy")

    for body in (upload.json(), listed.json(), edited.json()):
        assert (
            harness_actor_rules.KNOWLEDGE_ROLES
            not in body["knowledge_sources"]["files"]
        )
    assert given.status_code == 400, given.content
    assert named.status_code == 400, named.content
    assert edited.status_code == 200, edited.content
    assert _roles(environment) == {ANSWERS: "evaluator_only", POLICY: "policy"}


@pytest.mark.parametrize(
    "name, content, why",
    [
        (
            "truncated.csv",
            b'id,name\n1,"Ann\n2,Bob\n',
            "line 2: a quoted field is never closed",
        ),
        (
            "rows.json",
            b'{"id": 1}',
            "seed records in JSON are a list of objects, one per row",
        ),
        ("notes.md", b"orders", "seed records are CSV or JSON"),
    ],
)
def test_seed_records_that_cannot_be_read_as_rows_are_refused_at_attach(
    user, workspace, storage, auth_client, name, content, why
):
    environment = _built(user, workspace, f"roles-seed-{name}")

    uploaded = _upload(auth_client, environment, name, content, role="seed_records")
    attached = _upload(auth_client, environment, name, content)
    given = _set(auth_client, environment, f"knowledge/{name}", "seed_records")

    assert uploaded.status_code == 400, uploaded.content
    assert uploaded.json()["error"] == "upload_invalid"
    assert uploaded.json()["message"] == f"{name}: {why}"
    assert attached.status_code == 200, attached.content
    assert given.status_code == 400, given.content
    assert given.json()["error"] == "seed_records_invalid"
    assert given.json()["message"] == f"{name} cannot be read as seed records: {why}"
    assert _roles(environment) == {}


def test_seed_records_json_that_does_not_parse_names_its_line():
    from simulate.services.harness_seed_joins import seed_records_problem

    assert (
        seed_records_problem("knowledge/bad.json", b'[{"id": 1},\n{"id": }]')
        == "line 2: not valid JSON (Expecting value)"
    )
    assert seed_records_problem("knowledge/orders.csv", b"id\n1\n") is None
    assert seed_records_problem("knowledge/orders.json", b'[{"id": 1}]') is None


@pytest.mark.parametrize("role", ["policy", "evaluator_only"])
def test_a_malformed_csv_is_still_taken_as_a_policy_or_evaluator_only_file(
    user, workspace, storage, auth_client, role
):
    environment = _built(user, workspace, f"roles-loose-{role}")

    uploaded = _upload(
        auth_client, environment, "truncated.csv", b'id,name\n1,"Ann\n', role=role
    )

    assert uploaded.status_code == 200, uploaded.content
    assert _roles(environment) == {"knowledge/truncated.csv": role}


def test_a_role_typo_names_the_roles_there_are(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "roles-typo")
    assert (
        _upload(auth_client, environment, "refund policy.md", b"30 days").status_code
        == 200
    )

    refused = _set(auth_client, environment, POLICY, "seed_record")
    uploaded = _upload(auth_client, environment, "faq.md", b"q", role="polcy")

    expected = '"{}" is not a file role: use policy, seed_records, evaluator_only.'
    for response, typo in ((refused, "seed_record"), (uploaded, "polcy")):
        assert response.status_code == 400, response.content
        assert response.json()["message"] == f"role: {expected.format(typo)}"


@pytest.mark.parametrize(
    "sealed, served",
    [
        ({"seed_records_loaded": False}, False),
        ({"seed_records_loaded": True}, True),
        ({}, None),
    ],
    ids=["context-only", "loaded", "unsaid"],
)
def test_whether_seed_records_reach_the_agents_tools_is_served_as_sealed(
    sealed, served
):
    """The attach UI reads it: false when the agent's tools serve their own data, so seed records are context only."""
    sources = harness_actor_rules.knowledge_sources({}, sealed, [])

    assert sources["seed_records_loaded"] is served
