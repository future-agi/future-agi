"""Publish by content hash and batch fetch by hash, through real credentials."""

import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillBlob,
    HubSkillFile,
    HubSkillLabel,
    HubSkillLabelEvent,
    HubSkillUsageDaily,
    HubSkillVersion,
)
from model_hub.models.skills_hub_v12 import HubSkillContextQuarantine
from model_hub.services.skills_hub import file_refs, versions
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.file_refs import expand_file_refs
from model_hub.services.skills_hub.packages import file_sha256, manifest_digest
from model_hub.services.skills_hub.versions import publish_by_name
from model_hub.tests.skills_hub import test_api_endpoints as fixtures
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

BASE = fixtures.BASE
client = fixtures.client
credentials = fixtures.credentials
push = fixtures.push
result = fixtures.result
row_counts = fixtures.row_counts
stale = fixtures.stale
pytestmark = pytest.mark.django_db

POLICY = "Refunds above 100 need a lead's approval."
HASH = "a" * 64
# Shaped like a provider token but assembled here, so no credential-like literal.
SECRET_SHAPED = "ghp_" + "z" * 36


@pytest.fixture(autouse=True)
def file_refs_enabled(settings):
    settings.SKILLS_FILE_REFS_ENABLED = True


def ref(path, text):
    return {"path": path, "sha256": file_sha256(text)}


def post(client, body):
    return client.post(BASE + "publish/", body, format="json")


def policy_file(text=POLICY):
    return {"path": "references/policy.md", "content": text}


def all_counts():
    """Every row a publish can write, across all tenants."""
    return (
        HubSkill.no_workspace_objects.count(),
        HubSkillVersion.objects.count(),
        HubSkillBlob.objects.count(),
        HubSkillFile.objects.count(),
        HubSkillLabel.objects.count(),
        HubSkillLabelEvent.objects.count(),
    )


def quarantine(version_id):
    version = HubSkillVersion.objects.select_related("skill").get(pk=version_id)
    HubSkillContextQuarantine.objects.create(
        organization_id=version.skill.organization_id,
        workspace_id=version.skill.workspace_id,
        version=version,
        revision=1,
        active=True,
        reason="Synthetic safety control",
    )


def stored_digest_matches(skill_id):
    """Every persisted version's digest is the digest of its own stored files."""
    for version in HubSkillVersion.objects.filter(skill_id=skill_id):
        stored = [
            {"path": path, "sha256": sha256}
            for path, sha256 in version.files.values_list("path", "sha256")
        ]
        assert manifest_digest(stored) == version.digest, version.number


def test_ref_publish_matches_content_publish(client, workspace, make_skill_files):
    first = push(client, make_skill_files(extra=[policy_file()]))
    skill_id = first["skill"]["id"]
    blobs_before = HubSkillBlob.objects.filter(
        organization_id=workspace.organization_id
    ).count()
    changed = make_skill_files(body="A changed instruction.")
    second = push(client, [changed[0], ref("references/policy.md", POLICY)])
    assert second["version"]["number"] == 2
    # The digest is the one a content push of the same file set stores.
    assert second["version"]["digest"] == manifest_digest(changed + [policy_file()])
    # Only the new SKILL.md added a blob; the policy blob is shared.
    assert (
        HubSkillBlob.objects.filter(organization_id=workspace.organization_id).count()
        == blobs_before + 1
    )
    old = HubSkillFile.objects.get(
        version__skill_id=skill_id, version__number=1, path="references/policy.md"
    )
    new = HubSkillFile.objects.get(
        version__skill_id=skill_id, version__number=2, path="references/policy.md"
    )
    assert old.blob_id == new.blob_id and new.sha256 == file_sha256(POLICY)
    stored_digest_matches(skill_id)


def test_ref_item_never_trusted_for_digest(client, workspace, make_skill_files):
    first = push(client, make_skill_files(extra=[policy_file()]))
    skill_id = first["skill"]["id"]
    changed = make_skill_files(body="A changed instruction.")[0]
    push(client, [changed, ref("references/policy.md", POLICY)])
    stored_digest_matches(skill_id)
    before = all_counts()
    # Content next to a hash is refused, never "verified and accepted".
    both = post(
        client,
        {
            "files": [
                make_skill_files(body="Third.")[0],
                {**policy_file("Other text."), "sha256": file_sha256(POLICY)},
            ]
        },
    )
    assert both.status_code == 400 and both.data["code"] == "invalid_file_input"
    # A stored row whose bytes no longer match its hash never yields a version.
    row = HubSkillFile.objects.filter(
        version__skill_id=skill_id, path="references/policy.md"
    ).first()
    HubSkillBlob.objects.filter(pk=row.blob_id).update(content="Tampered text.")
    for dry_run in (False, True):
        with patch.object(file_refs.logger, "warning") as warned:
            corrupt = post(
                client,
                {
                    "files": [
                        make_skill_files(body="Third.")[0],
                        ref("references/policy.md", POLICY),
                    ],
                    "dry_run": dry_run,
                },
            )
        assert corrupt.status_code == 422, corrupt.data
        assert corrupt.data["code"] == "file_refs_unresolved"
        # The caller sees an ordinary unresolved hash; the operator gets one log
        # line naming the skill, and no file text reaches it.
        warned.assert_called_once()
        logged = " ".join(map(str, warned.call_args.args))
        assert skill_id in logged and "Tampered text." not in logged
    # Restored bytes whose recorded size disagrees are the same corrupt row.
    HubSkillBlob.objects.filter(pk=row.blob_id).update(content=POLICY)
    HubSkillFile.objects.filter(blob_id=row.blob_id).update(size_bytes=1)
    with patch.object(file_refs.logger, "warning") as warned:
        sized = post(
            client,
            {
                "files": [
                    make_skill_files(body="Third.")[0],
                    ref("references/policy.md", POLICY),
                ]
            },
        )
    assert sized.status_code == 422 and sized.data["code"] == "file_refs_unresolved"
    warned.assert_called_once()
    assert all_counts() == before
    stored_digest_matches(skill_id)


@pytest.mark.parametrize(
    "item,code",
    [
        ({"path": "references/a.md"}, "invalid_file_input"),
        (
            {"path": "references/a.md", "content": "x", "sha256": HASH},
            "invalid_file_input",
        ),
        ({"path": "references/a.md", "sha256": HASH.upper()}, "invalid_file_input"),
        (
            {"path": "references/a.md", "sha256": "sha256:" + HASH},
            "invalid_file_input",
        ),
        ({"path": "references/a.md", "sha256": HASH[:63]}, "invalid_file_input"),
        ({"path": "references/a.md", "sha256": ""}, "invalid_file_input"),
        # A hash that is no string is a bad file item too, beside content or alone.
        ({"path": "references/a.md", "sha256": None}, "invalid_file_input"),
        ({"path": "references/a.md", "sha256": 123}, "invalid_file_input"),
        (
            {"path": "references/a.md", "content": "x", "sha256": None},
            "invalid_file_input",
        ),
        (
            {"path": "references/a.md", "content": "x", "sha256": 123},
            "invalid_file_input",
        ),
        ({"path": "SKILL.md", "sha256": HASH}, "skill_md_inline_required"),
    ],
)
def test_ref_wire_validation(client, workspace, make_skill_files, item, code):
    before = row_counts(workspace)
    files = [item] if item["path"] == "SKILL.md" else [*make_skill_files(), item]
    response = post(client, {"files": files})
    assert response.status_code == 400, response.data
    assert response.data["code"] == code
    dry = post(client, {"files": files, "dry_run": True})
    assert dry.status_code == 400 and dry.data["code"] == code
    assert row_counts(workspace) == before


def test_other_file_routes_still_require_content(client, make_skill_files):
    first = push(client, make_skill_files())
    path = BASE + first["skill"]["id"] + "/"
    only_hash = [{"path": "SKILL.md", "sha256": HASH}]
    for response in (
        client.post(BASE + "checks/", {"files": only_hash}, format="json"),
        client.post(
            path + "versions/",
            {"files": only_hash, "base_version": 1},
            format="json",
        ),
        client.put(
            path + "draft/",
            {"files": only_hash, "base_version": 1, "revision": 0},
            format="json",
        ),
    ):
        assert response.status_code == 400, response.data
        assert response.data["code"] == "invalid_selector"


def test_ref_resolution_is_scoped_without_oracle(
    client,
    organization,
    workspace,
    hub_other_workspace,
    hub_other_organization,
    hub_other_org_workspace,
    actor_for_workspace,
    make_skill_files,
):
    texts = {
        name: f"Only held by {name}."
        for name in ("same_workspace", "workspace", "org", "quarantined", "nowhere")
    }
    # The target skill: its first version holds the file, then it is quarantined.
    first = push(
        client,
        make_skill_files(
            extra=[{"path": "references/q.md", "content": texts["quarantined"]}]
        ),
    )
    push(client, make_skill_files(body="A second instruction."))
    quarantine(first["version"]["id"])
    # (a) another skill in the same workspace.
    push(
        client,
        make_skill_files(
            "other-desk",
            extra=[{"path": "a.md", "content": texts["same_workspace"]}],
        ),
    )
    # (b) a skill of the same name in another workspace of the organization, and
    # (c) one in another organization.
    for org, space, key in (
        (organization, hub_other_workspace, "workspace"),
        (hub_other_organization, hub_other_org_workspace, "org"),
    ):
        publish_by_name(
            organization=org,
            workspace=space,
            actor=actor_for_workspace(space),
            files=make_skill_files(extra=[{"path": "b.md", "content": texts[key]}]),
            note="",
            labels=[],
            acknowledge_warnings=True,
        )
    before = all_counts()
    bodies = set()
    for text in texts.values():
        for dry_run in (False, True):
            response = post(
                client,
                {
                    "files": [
                        make_skill_files(body="A third instruction.")[0],
                        ref("references/x.md", text),
                    ],
                    "dry_run": dry_run,
                },
            )
            assert response.status_code == 422, response.data
            assert response.data["code"] == "file_refs_unresolved"
            assert response.data["detail"] == {
                "missing": [ref("references/x.md", text)]
            }
            bodies.add(
                json.dumps(response.data, sort_keys=True).replace(
                    file_sha256(text), "<hash>"
                )
            )
    # Byte-identical apart from the echoed hash: nothing tells the causes apart.
    assert len(bodies) == 1
    assert all_counts() == before


def test_missing_refs_are_listed_in_input_order(client, make_skill_files):
    push(client, make_skill_files(extra=[policy_file()]))
    response = post(
        client,
        {
            "files": [
                make_skill_files(body="A changed instruction.")[0],
                ref("z.md", "Unknown z."),
                ref("references/policy.md", POLICY),
                ref("a.md", "Unknown a."),
            ]
        },
    )
    assert response.status_code == 422, response.data
    assert response.data["detail"]["missing"] == [
        ref("z.md", "Unknown z."),
        ref("a.md", "Unknown a."),
    ]


def test_new_identity_resolves_no_refs(client, workspace, make_skill_files):
    before = all_counts()
    response = post(
        client,
        {"files": [*make_skill_files("fresh-desk"), ref("references/a.md", POLICY)]},
    )
    assert response.status_code == 422, response.data
    assert response.data["code"] == "file_refs_unresolved"
    assert all_counts() == before
    assert not HubSkill.no_workspace_objects.filter(
        workspace=workspace, name="fresh-desk"
    ).exists()


def test_unreadable_skill_md_reports_the_ordinary_checks(client, make_skill_files):
    push(client, make_skill_files(extra=[policy_file()]))
    before = all_counts()
    response = post(
        client,
        {
            "files": [
                {"path": "SKILL.md", "content": "No frontmatter here.\n"},
                ref("references/policy.md", POLICY),
            ]
        },
    )
    assert response.status_code == 422, response.data
    assert response.data["code"] == "checks_failed"
    assert response.data["detail"]["summary"]["errors"] >= 1
    assert all_counts() == before


@pytest.mark.parametrize(
    "text,code",
    [("", "file_empty"), (f"{SECRET_SHAPED}\n", "secret_suspected")],
    ids=["empty", "secret"],
)
def test_checks_run_on_expanded_content(client, make_skill_files, text, code):
    push(
        client,
        make_skill_files(extra=[{"path": "notes.md", "content": text}]),
        acknowledge_warnings=True,
    )
    files = [
        make_skill_files(body="A changed instruction.")[0],
        ref("notes.md", text),
    ]
    for dry_run in (False, True):
        warned = post(client, {"files": files, "dry_run": dry_run})
        assert warned.status_code == 422, warned.data
        assert warned.data["code"] == "warnings_unacknowledged"
        items = warned.data["detail"]["items"]
        assert [item["path"] for item in items if item["code"] == code] == ["notes.md"]
        # The finding is redacted: the referenced bytes are never echoed.
        assert SECRET_SHAPED not in json.dumps(warned.data)
    published = push(client, files, acknowledge_warnings=True)
    assert published["version"]["number"] == 2


def test_ref_with_head_guards_and_unchanged(client, workspace, make_skill_files):
    first = push(client, make_skill_files(extra=[policy_file()]))
    second = push(
        client, make_skill_files(body="Another writer.", extra=[policy_file()])
    )
    changed = make_skill_files(body="A changed instruction.")[0]
    items = [changed, ref("references/policy.md", POLICY)]
    detail = stale(
        post(
            client,
            {
                "files": items,
                "expected_head_version": 1,
                "expected_head_digest": first["version"]["digest"],
            },
        )
    )
    assert detail["latest_version"] == 2
    assert detail["candidate_digest"] == manifest_digest([changed, policy_file()])
    published = push(
        client,
        items,
        expected_head_version=2,
        expected_head_digest=second["version"]["digest"],
    )
    assert published["version"]["number"] == 3
    before = row_counts(workspace)
    unchanged = push(client, items, status=200)
    assert unchanged["unchanged"] and unchanged["version"]["number"] == 3
    assert row_counts(workspace) == before
    preview = push(
        client,
        [make_skill_files(body="A dry run.")[0], ref("references/policy.md", POLICY)],
        status=200,
        dry_run=True,
    )
    assert preview["action"] == "publish" and preview["next_version"] == 4
    assert preview["file_count"] == 2
    assert preview["total_bytes"] == len(
        make_skill_files(body="A dry run.")[0]["content"].encode()
    ) + len(POLICY.encode())
    assert preview["changes"] == {
        "added": 0,
        "removed": 0,
        "modified": 1,
        "unchanged": 1,
    }
    assert row_counts(workspace) == before


@pytest.mark.parametrize("limit", ["MAX_FILES", "MAX_VERSION_BYTES"])
def test_expanded_limits_still_apply(client, make_skill_files, limit):
    files = make_skill_files(extra=[policy_file()])
    push(client, files)
    smallest = {
        "MAX_FILES": len(files),
        "MAX_VERSION_BYTES": sum(len(f["content"].encode()) for f in files),
    }[limit]
    extra = {"path": "references/more.md", "content": "One file more."}
    as_refs = [files[0], ref("references/policy.md", POLICY), extra]
    as_content = [*files, extra]
    with patch(f"model_hub.services.skills_hub.checks.{limit}", smallest):
        refused = post(client, {"files": as_refs})
        expected = post(client, {"files": as_content})
    assert expected.status_code == 422, expected.data
    assert refused.status_code == expected.status_code, refused.data
    assert refused.data["code"] == expected.data["code"] == "checks_failed"
    assert [item["code"] for item in refused.data["detail"]["items"]] == [
        item["code"] for item in expected.data["detail"]["items"]
    ]


@pytest.mark.parametrize("dry_run", [False, True], ids=["publish", "dry-run"])
def test_too_many_refs_are_refused_before_any_lookup(client, make_skill_files, dry_run):
    push(client, make_skill_files(extra=[policy_file()]))
    files = [
        make_skill_files(body="A changed instruction.")[0],
        *[ref(f"references/copy-{number}.md", POLICY) for number in range(3)],
    ]
    before = all_counts()
    with (
        patch("model_hub.services.skills_hub.checks.MAX_FILES", 3),
        patch.object(file_refs, "skills_for_request_scope") as lookup,
    ):
        refused = post(client, {"files": files, "dry_run": dry_run})
    assert refused.status_code == 422, refused.data
    assert refused.data["code"] == "checks_failed"
    assert "too_many_files" in [
        item["code"] for item in refused.data["detail"]["items"]
    ]
    # Refused on the count alone: the skill was never looked up.
    lookup.assert_not_called()
    assert all_counts() == before


@pytest.mark.parametrize("dry_run", [False, True], ids=["publish", "dry-run"])
def test_refs_stop_reading_blobs_at_the_size_limit(client, make_skill_files, dry_run):
    # Distinct content of equal size, so every ref has its own hash.
    texts = [f"Reference text {number:02d}. " * 25 for number in range(10)]
    sizes = [len(text.encode()) for text in texts]
    push(
        client,
        make_skill_files(
            extra=[
                {"path": f"references/doc-{number}.md", "content": text}
                for number, text in enumerate(texts)
            ]
        ),
    )
    assert len({file_sha256(text) for text in texts}) == len(texts)
    files = [
        make_skill_files(body="A changed instruction.")[0],
        *[
            ref(f"references/doc-{number}.md", text)
            for number, text in enumerate(texts)
        ],
    ]
    before = all_counts()
    # Two files fit; the third passes the limit.
    limit = 2 * sizes[0] + 1
    allowed, running = 0, 0
    for size in sizes:
        allowed += 1
        running += size
        if running > limit:
            break
    assert 0 < allowed < len(texts)
    with (
        patch("model_hub.services.skills_hub.checks.MAX_VERSION_BYTES", limit),
        patch.object(file_refs, "_load", wraps=file_refs._load) as blob_read,
        patch.object(
            file_refs, "run_checks", wraps=file_refs.run_checks
        ) as bounded_checks,
    ):
        refused = post(client, {"files": files, "dry_run": dry_run})
    assert refused.status_code == 422, refused.data
    assert refused.data["code"] == "checks_failed"
    assert "bundle_too_large" in [
        item["code"] for item in refused.data["detail"]["items"]
    ]
    # One read, for only the references up to the one that passed the limit; the
    # rest were neither read nor expanded.
    assert blob_read.call_count == 1
    assert len(blob_read.call_args.args[1]) == allowed == 3
    assert [len(call.args[0]) for call in bounded_checks.call_args_list] == [
        1 + allowed
    ]
    assert all_counts() == before


def test_locate_picks_the_newest_eligible_version(
    organization, workspace, hub_actor, make_skill_files
):
    published = [
        publish_by_name(
            organization=organization,
            workspace=workspace,
            actor=hub_actor,
            files=make_skill_files(body=f"Revision {number}.", extra=[policy_file()]),
            note="",
            labels=[],
            acknowledge_warnings=True,
        ).version
        for number in range(1, 4)
    ]
    skill = published[0].skill
    digest = file_sha256(POLICY)
    assert file_refs._locate(skill, [digest])[digest].version_id == published[2].pk
    # With the newest version quarantined, the next newest eligible one is chosen.
    quarantine(published[2].pk)
    assert file_refs._locate(skill, [digest])[digest].version_id == published[1].pk
    quarantine(published[1].pk)
    assert file_refs._locate(skill, [digest])[digest].version_id == published[0].pk
    quarantine(published[0].pk)
    assert file_refs._locate(skill, [digest]) == {}


@pytest.mark.parametrize("dry_run", [False, True], ids=["publish", "dry-run"])
@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "head-guarded"])
@pytest.mark.parametrize("race", ["quarantine", "archive"])
def test_stale_file_refs_race(
    organization, workspace, hub_actor, make_skill_files, race, guarded, dry_run
):
    """A source version that stops being usable before the lock is refused.

    The competing change runs inside the push's own transaction, so a rolled-back
    row count would prove nothing. The write steps are replaced by failures, and
    only the recheck can end the push first, with stale_file_refs.
    """
    first = publish_by_name(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        files=make_skill_files(extra=[policy_file()]),
        note="",
        labels=[],
        acknowledge_warnings=True,
    )
    # The seam sits after the refs were read and before the locked lookup: the
    # lock itself for a publish, the scope check just before it for a dry run.
    seam = "skills_for_request_scope" if dry_run else "scoped_skill"
    push_by_name = versions.preview_publish_by_name if dry_run else publish_by_name
    original = getattr(versions, seam)
    fired = []

    def disturb_then_run(*args, **kwargs):
        # Runs once.
        if not fired:
            fired.append(True)
            if race == "quarantine":
                quarantine(first.version.pk)
            else:
                versions.archive_skill(skill=first.version.skill, actor=hub_actor)
        return original(*args, **kwargs)

    guard = (
        {"expected_head_version": 1, "expected_head_digest": first.version.digest}
        if guarded
        else {}
    )
    wrote = AssertionError("a stale file reference reached a write")
    with (
        patch.object(versions, seam, side_effect=disturb_then_run),
        patch.object(versions, "_create_identity", side_effect=wrote),
        patch.object(versions, "_publish_checked", side_effect=wrote),
        pytest.raises(SkillsHubError) as error,
    ):
        push_by_name(
            organization=organization,
            workspace=workspace,
            actor=hub_actor,
            files=[
                make_skill_files(body="A changed instruction.")[0],
                ref("references/policy.md", POLICY),
            ],
            note="",
            labels=[],
            acknowledge_warnings=True,
            **guard,
        )
    assert fired, "the competing change did not run"
    assert error.value.code == "stale_file_refs" and error.value.status == 409


def test_content_only_push_is_not_touched(organization, workspace, make_skill_files):
    files = make_skill_files(extra=[policy_file()])
    expanded, sources = expand_file_refs(organization, workspace, files)
    assert expanded is files and sources is None


def test_flag_off(client, settings, make_skill_files):
    first = push(client, make_skill_files(extra=[policy_file()]))
    url = BASE + first["skill"]["id"] + "/versions/1/files/by-hash/"
    assert result(client.get(url, {"hashes": file_sha256(POLICY)}))["files"]
    settings.SKILLS_FILE_REFS_ENABLED = False
    before = all_counts()
    refused = post(
        client,
        {
            "files": [
                make_skill_files(body="A changed instruction.")[0],
                ref("references/policy.md", POLICY),
            ]
        },
    )
    assert refused.status_code == 400 and refused.data["code"] == "file_refs_disabled"
    # An item without content keeps the error it had before references existed.
    missing = post(
        client,
        {"files": [*make_skill_files(), {"path": "references/policy.md"}]},
    )
    assert missing.status_code == 400 and missing.data["code"] == "invalid_selector"
    # The route is absent, even for a query that would otherwise be invalid.
    for query in ({"hashes": file_sha256(POLICY)}, {"hashes": "not-a-hash"}, {}):
        assert client.get(url, query).status_code == 404, query
    assert all_counts() == before
    # Content pushes are unaffected, including a hash sent next to its content as
    # a manifest lists it, whatever its value: it was always ignored and still is.
    for number, value in enumerate([None, 123, ["x"], "f" * 64], start=2):
        files = [make_skill_files(body=f"Still works {number}.")[0], policy_file()]
        both = push(client, [files[0], {**policy_file(), "sha256": value}])
        assert both["version"]["number"] == number
        assert both["version"]["digest"] == manifest_digest(files)


def by_hash_url(skill_id, number):
    return f"{BASE}{skill_id}/versions/{number}/files/by-hash/"


def fetch_total():
    return sum(HubSkillUsageDaily.objects.values_list("count", flat=True))


def test_by_hash_fetch(client, make_skill_files):
    other = "Only in the first version."
    first = push(
        client,
        make_skill_files(
            extra=[
                {"path": "a.md", "content": POLICY},
                {"path": "b.md", "content": POLICY},
                {"path": "c.md", "content": other},
            ]
        ),
    )
    skill_id = first["skill"]["id"]
    push(
        client,
        make_skill_files(body="A second instruction.", extra=[policy_file()]),
    )
    in_policy, in_other = file_sha256(POLICY), file_sha256(other)
    assert fetch_total() == 0
    # Duplicate hashes collapse; duplicate-content paths are grouped.
    data = result(
        client.get(
            by_hash_url(skill_id, 1),
            {"hashes": f"{in_policy},{in_other},{in_policy}"},
        )
    )
    assert data["skill_id"] == skill_id and data["version"] == 1
    assert data["digest"] == first["version"]["digest"]
    assert [file["sha256"] for file in data["files"]] == [in_policy, in_other]
    grouped = data["files"][0]
    assert grouped["paths"] == ["a.md", "b.md"] and grouped["content"] == POLICY
    assert grouped["size_bytes"] == len(POLICY.encode())
    assert data["files"][1]["paths"] == ["c.md"] and data["missing"] == []
    assert fetch_total() == 1
    # A hash held only by another version, and an unknown one, are missing: the
    # lookup never leaves the requested version.
    unknown = "0" * 64
    data = result(
        client.get(by_hash_url(skill_id, 2), {"hashes": f"{in_other},{unknown}"})
    )
    assert data["files"] == [] and data["missing"] == [in_other, unknown]
    assert fetch_total() == 1  # No file was returned, so no fetch is recorded.
    no_such_version = client.get(by_hash_url(skill_id, 9), {"hashes": in_policy})
    assert no_such_version.status_code == 404


@pytest.mark.parametrize(
    "hashes",
    [
        "",
        ",",
        "g" * 64,
        "A" * 64,
        "sha256:" + "a" * 64,
        "a" * 63,
        "a" * 64 + ",",
        ",".join(f"{index:064x}" for index in range(26)),
    ],
    ids=[
        "empty",
        "comma",
        "not-hex",
        "uppercase",
        "prefixed",
        "short",
        "trailing-comma",
        "26-distinct",
    ],
)
def test_by_hash_fetch_validates_the_hash_list(client, make_skill_files, hashes):
    skill_id = push(client, make_skill_files())["skill"]["id"]
    response = client.get(by_hash_url(skill_id, 1), {"hashes": hashes})
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_selector"
    assert client.get(by_hash_url(skill_id, 1)).status_code == 400


def test_by_hash_fetch_limits(client, make_skill_files):
    skill_id = push(client, make_skill_files())["skill"]["id"]
    distinct = [f"{index:064x}" for index in range(25)]
    url = by_hash_url(skill_id, 1)
    exact = result(client.get(url, {"hashes": ",".join(distinct)}))
    assert exact["files"] == [] and exact["missing"] == distinct
    # Repeats collapse before the cap applies.
    repeated = result(client.get(url, {"hashes": ",".join([*distinct, distinct[0]])}))
    assert repeated["missing"] == distinct


def test_by_hash_fetch_follows_the_file_read_rules(
    client,
    user,
    organization,
    workspace,
    hub_other_workspace,
    hub_other_organization,
    hub_other_org_workspace,
    actor_for_workspace,
    make_skill_files,
):
    first = push(client, make_skill_files(extra=[policy_file()]))
    skill_id = first["skill"]["id"]
    query = {"hashes": file_sha256(POLICY)}
    # A skill of another workspace or organization is not found.
    for org, space in (
        (organization, hub_other_workspace),
        (hub_other_organization, hub_other_org_workspace),
    ):
        foreign = publish_by_name(
            organization=org,
            workspace=space,
            actor=actor_for_workspace(space),
            files=make_skill_files(extra=[policy_file()]),
            note="",
            labels=[],
            acknowledge_warnings=True,
        )
        response = client.get(by_hash_url(foreign.version.skill.pk, 1), query)
        assert response.status_code == 404, response.data
    # A read-only member can read.
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(role=OrganizationRoles.WORKSPACE_VIEWER, level=Level.VIEWER)
    assert result(client.get(by_hash_url(skill_id, 1), query))["files"]
    # A quarantined version is refused, as a file read refuses it.
    quarantine(first["version"]["id"])
    path = BASE + skill_id + "/versions/1/files/"
    read = client.get(path, {"path": "references/policy.md"})
    refused = client.get(by_hash_url(skill_id, 1), query)
    assert refused.status_code == read.status_code == 422, refused.data
    assert refused.data["code"] == read.data["code"] == "context_quarantined"


@pytest.fixture
def system_client(organization, workspace, settings):
    """An organization system key: a consumer with no user behind it."""
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]
    key = OrgApiKey.objects.create(
        name="Skills test system consumer",
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        type="system",
        user=None,
        organization=organization,
        workspace=workspace,
    )
    value = APIClient()
    value.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return value, key


def test_system_key_publishes_by_hash_and_fetches_like_a_file_read(
    system_client, make_skill_files
):
    api, key = system_client
    first = push(api, make_skill_files(extra=[policy_file()]))
    skill_id = first["skill"]["id"]
    changed = make_skill_files(body="A changed instruction.")
    # The system key has no user, but it publishes a ref through the same rules.
    published = push(api, [changed[0], ref("references/policy.md", POLICY)])
    assert published["version"]["number"] == 2
    assert published["version"]["digest"] == manifest_digest([*changed, policy_file()])
    stored_digest_matches(skill_id)
    # The same key fetches by hash, recorded as one fetch under its own identity.
    query = {"hashes": file_sha256(POLICY)}
    fetched = result(api.get(by_hash_url(skill_id, 2), query))
    assert [file["content"] for file in fetched["files"]] == [POLICY]
    assert fetch_total() == 1
    assert set(HubSkillUsageDaily.objects.values_list("consumer_key", flat=True)) == {
        f"key:{key.pk}"
    }
    # A quarantined version is refused exactly as the file read refuses it.
    quarantine(published["version"]["id"])
    read = api.get(
        f"{BASE}{skill_id}/versions/2/files/", {"path": "references/policy.md"}
    )
    refused = api.get(by_hash_url(skill_id, 2), query)
    assert refused.status_code == read.status_code == 422, refused.data
    assert refused.data["code"] == read.data["code"] == "context_quarantined"
