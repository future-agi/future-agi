"""A version that can be published can be installed by ``fagi skills sync``.

Sync refuses a SKILL.md with a Claude Code shell command, a SKILL.md below the
root and a repeated frontmatter option. The checks report all three as errors,
so publishing refuses them too.
"""

import uuid

import pytest
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from model_hub.models.skills_hub import HubSkillVersion
from model_hub.services.skills_hub import checks
from model_hub.services.skills_hub.v12.compiler import check_context_files

BASE = "/model-hub/skills/"
DESCRIPTION = "Use when a support request needs a clear and verifiable next step."


def skill(body="Follow the approved policy.\n", header=None):
    header = header or f"name: help-desk\ndescription: {DESCRIPTION}"
    return {"path": "SKILL.md", "content": f"---\n{header}\n---\n{body}"}


def found(files, code, **kwargs):
    items = checks.run_checks(files, expected_name="help-desk", **kwargs)["items"]
    return [
        (item["severity"], item["path"], item.get("line"))
        for item in items
        if item["code"] == code
    ]


NESTED = {
    "path": "extras/inner/SKILL.md",
    "content": f"---\nname: inner\ndescription: {DESCRIPTION}\n---\nInner.\n",
}
DUPLICATE_NAME = f"name: help-desk\ndescription: {DESCRIPTION}\nname: help-desk"
REFUSED = {
    "shell_substitution": [skill("Status: !`git status`\n")],
    "skill_md_nested": [skill(), NESTED],
    "frontmatter_duplicate_key": [skill(header=DUPLICATE_NAME)],
}


@pytest.mark.parametrize(
    "body,line",
    [
        ("Status: !`git status`\n", 5),
        ("One\nTwo ! `git status`\n", 6),
        ("Non-breaking !\u00a0`git status`\n", 5),
        ("Text\n```!\ngit status\n```\n", 6),
        ("Prose that shows ```! in a line\n", 5),
        ("> - ```bash !\n> git status\n", 5),
        ("~~~ sh!\ngit status\n~~~\n", 5),
        ("Inside a fence:\n```md\n!`git status`\n```\n", 7),
    ],
)
def test_shell_commands_claude_code_would_run_are_errors(body, line):
    assert found([skill(body)], "shell_substitution") == [("error", "SKILL.md", line)]


@pytest.mark.parametrize(
    "body",
    [
        "Run `git status` first!\n",
        "Done! See `notes`.\n",
        "Stop!\n`git status`\n",
        "```x``` then!\n",
        "```bash\necho hi!\n```\n",
        "![diagram](https://example.com/a.png)\n",
    ],
)
def test_ordinary_markdown_is_not_a_shell_command(body):
    assert found([skill(body)], "shell_substitution") == []


def test_other_files_match_what_sync_installs():
    """Claude Code runs commands from SKILL.md alone, and sync installs a guide
    that shows one, so there it is a warning. Scripts are not Markdown."""
    text = "Example: !`git status`\n"
    guide = {"path": "references/guide.md", "content": text}
    script = {"path": "scripts/run.sh", "content": text}
    assert found([skill(), guide, script], "shell_substitution") == [
        ("warning", "references/guide.md", 1)
    ]


def test_nested_skill_is_an_error_at_any_depth():
    files = [skill(), NESTED, {**NESTED, "path": "inner/SKILL.md"}]
    assert found(files, "skill_md_nested") == [
        ("error", "extras/inner/SKILL.md", None),
        ("error", "inner/SKILL.md", None),
    ]
    # Sync matches this exact name only.
    lookalike = {**NESTED, "path": "docs/NOT_SKILL.md"}
    assert found([skill(), lookalike], "skill_md_nested") == []


def test_repeated_top_level_options_are_errors():
    code = "frontmatter_duplicate_key"
    assert found([skill(header=DUPLICATE_NAME)], code) == [("error", "SKILL.md", 4)]
    header = f"{DUPLICATE_NAME}\ndescription: {DESCRIPTION}\nlicense: MIT"
    assert [line for *_, line in found([skill(header=header)], code)] == [4, 5]
    nested = (
        f"name: help-desk\ndescription: {DESCRIPTION}\n"
        "metadata:\n  name: other\n  owner: support"
    )
    assert found([skill(header=nested)], code) == []


@pytest.mark.parametrize("code", REFUSED)
def test_stored_versions_stay_usable(code):
    """A version published before these rules is still read, tested and compiled."""
    result = checks.run_checks(REFUSED[code], expected_name="help-desk", stored=True)
    assert result["summary"]["errors"] == 0
    assert {i["severity"] for i in result["items"] if i["code"] == code} == {"warning"}


def test_linked_skills_of_an_agent_context_are_not_nested_skills():
    files = [
        {"path": "AGENTS.md", "content": "Follow the linked skills.\n"},
        {**skill(), "path": "skills/help-desk/SKILL.md"},
    ]
    result = check_context_files(files=files, complete=True)
    assert result["summary"]["errors"] == 0


@pytest.fixture
def client(user, workspace, organization):
    key = OrgApiKey.objects.create(
        name="Skills policy test",
        api_key=f"test-{uuid.uuid4()}",
        secret_key=f"test-{uuid.uuid4()}",
        type="user",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.mark.django_db
@pytest.mark.parametrize("code", REFUSED)
def test_checks_and_publish_refuse_what_sync_refuses(client, code):
    files = REFUSED[code]

    checked = client.post(BASE + "checks/", {"files": files}, format="json")

    assert checked.status_code == 200, checked.content
    report = checked.json()["result"]
    assert report["summary"]["errors"] >= 1
    assert code in {i["code"] for i in report["items"] if i["severity"] == "error"}

    published = client.post(
        BASE + "publish/",
        {"files": files, "acknowledge_warnings": True, "expected_release_revision": 0},
        format="json",
    )
    assert published.status_code == 422, published.content
    assert published.json()["code"] == "checks_failed"
    assert not HubSkillVersion.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("code", REFUSED)
def test_publishing_a_draft_refuses_what_sync_refuses(client, hub_skill, code):
    path = f"{BASE}{hub_skill.pk}/draft/"
    draft = client.get(path).json()["result"]
    saved = client.put(
        path,
        {"files": REFUSED[code], "base_version": None, "revision": draft["revision"]},
        format="json",
    )
    assert saved.status_code == 200, saved.content

    published = client.post(
        f"{path}publish/",
        {"acknowledge_warnings": True, "expected_release_revision": 0},
        format="json",
    )

    assert published.status_code == 422, published.content
    assert published.json()["code"] == "checks_failed"
    assert not HubSkillVersion.objects.exists()
