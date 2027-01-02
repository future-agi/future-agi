"""KB search is limited to knowledge bases the caller's workspace can see.

Retrieval is scoped by the authenticated organization, and the knowledge base
itself must be visible from the caller's workspace before any chunk is read.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from ai_tools.tools.web import kb_search
from ai_tools.tools.web.kb_search import KBSearchTool
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.services.knowledge_base_search import Contents, Found, Passage
from tfc.constants.levels import Level

SENTENCE = "The blue heron nests beside the north reservoir every spring."


@pytest.fixture
def search(monkeypatch):
    """The search behind the tool. ``test_knowledge_base_search`` tests which text
    it may show."""
    found = MagicMock(return_value=Found([], Contents()))
    monkeypatch.setattr(
        "model_hub.services.knowledge_base_search.closest_passages", found
    )
    return found


def _workspace(tool_context, name):
    return Workspace.objects.create(
        name=name,
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )


def _member_context(tool_context, workspace):
    """A non-admin organization member who belongs only to ``workspace``."""
    organization = tool_context.organization
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="pass123",
        name="Member",
        organization=organization,
        organization_role="Member",
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={"role": "Member", "level": Level.MEMBER, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": "workspace_member",
            "level": Level.WORKSPACE_MEMBER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    return ToolContext(user=member, organization=organization, workspace=workspace)


@pytest.fixture
def indexed_kb(tool_context, search):
    """A one-sentence knowledge base in workspace B, plus callers for A and B.

    The vector store has no workspace column, so the mock returns the chunk
    for any query in the organization. Only the tool can tell the callers apart.
    """
    workspace_a = _workspace(tool_context, "Workspace A")
    workspace_b = _workspace(tool_context, "Workspace B")
    kb = KnowledgeBaseFile.objects.create(
        name="Reservoir Notes",
        organization=tool_context.organization,
        workspace=workspace_b,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )
    search.return_value = Found(
        [Passage(SENTENCE, 0.01, "reservoir-notes-file")], Contents()
    )
    return SimpleNamespace(
        kb=kb,
        member_a=_member_context(tool_context, workspace_a),
        member_b=_member_context(tool_context, workspace_b),
    )


def _search(kb, context):
    return run_tool(
        "search_knowledge_base",
        {"query": SENTENCE, "kb_id": str(kb.id)},
        context,
    )


def test_member_of_another_workspace_gets_not_found(indexed_kb, search):
    result = _search(indexed_kb.kb, indexed_kb.member_a)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert result.data is None
    assert SENTENCE not in result.content
    assert "Reservoir Notes" not in result.content
    assert "reservoir-notes-file" not in result.content
    search.assert_not_called()


def test_member_of_the_kb_workspace_gets_the_document(indexed_kb, search):
    result = _search(indexed_kb.kb, indexed_kb.member_b)

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    assert [row["chunk_text"] for row in result.data["results"]] == [SENTENCE]
    search.assert_called_once()
    assert search.call_args.args[0] == str(indexed_kb.kb.id)


def test_same_kb_and_query_differ_only_by_caller_workspace(indexed_kb, search):
    denied = _search(indexed_kb.kb, indexed_kb.member_a)
    allowed = _search(indexed_kb.kb, indexed_kb.member_b)

    assert denied.error_code == "NOT_FOUND"
    assert SENTENCE not in denied.content
    assert not allowed.is_error, allowed.content
    assert SENTENCE in allowed.content
    assert search.call_count == 1


@pytest.mark.parametrize(
    "kb_id",
    ["not-a-uuid", "87654321-4321-8765-4321-876543218765"],
    ids=["malformed", "unknown"],
)
def test_unknown_kb_id_gets_not_found(tool_context, search, kb_id):
    result = run_tool(
        "search_knowledge_base",
        {"query": SENTENCE, "kb_id": kb_id},
        tool_context,
    )

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    search.assert_not_called()


@pytest.fixture
def other_organization_kbs(tool_context, search):
    """Two knowledge bases owned by a second organization.

    One has no workspace and one is in that organization's default workspace.
    The mock returns the chunk for any id, so only the tool decides access.
    """
    other_organization = Organization.objects.create(name="Other Organization")
    other_default = Workspace.objects.create(
        name="Other Default",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=tool_context.user,
    )
    no_workspace = KnowledgeBaseFile.objects.create(
        name="Other Notes",
        organization=other_organization,
        workspace=None,
        status=StatusType.COMPLETED.value,
        created_by="Other User",
    )
    default_workspace = KnowledgeBaseFile.objects.create(
        name="Other Default Notes",
        organization=other_organization,
        workspace=other_default,
        status=StatusType.COMPLETED.value,
        created_by="Other User",
    )
    no_workspace.refresh_from_db()
    assert no_workspace.workspace_id is None
    assert no_workspace.organization_id == other_organization.id
    search.return_value = Found(
        [Passage(SENTENCE, 0.01, "reservoir-notes-file")], Contents()
    )
    return SimpleNamespace(
        no_workspace=no_workspace,
        default_workspace=default_workspace,
    )


def _no_workspace_context(tool_context, *, organization_wide=False):
    return ToolContext(
        user=tool_context.user,
        organization=tool_context.organization,
        workspace=None,
        organization_wide=organization_wide,
    )


@pytest.mark.parametrize("kb_name", ["no_workspace", "default_workspace"])
def test_default_workspace_caller_gets_not_found_for_other_organization_kb(
    tool_context, other_organization_kbs, search, kb_name
):
    assert tool_context.workspace.is_default
    kb = getattr(other_organization_kbs, kb_name)

    result = _search(kb, tool_context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert result.data is None
    assert SENTENCE not in result.content
    search.assert_not_called()


def test_context_without_workspace_gets_not_found_for_another_workspaces_kb(
    indexed_kb, tool_context, search
):
    """A caller that names no workspace does not see every workspace of its
    organization: the KB in non-default workspace B is not found."""
    context = _no_workspace_context(tool_context)

    result = _search(indexed_kb.kb, context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert result.data is None
    assert SENTENCE not in result.content
    search.assert_not_called()


@pytest.mark.parametrize("in_default_workspace", [False, True])
def test_context_without_workspace_sees_what_the_default_workspace_sees(
    tool_context, search, in_default_workspace
):
    """A KB with no workspace, or in the active default workspace of the
    organization, is found for a caller that names no workspace."""
    assert tool_context.workspace.is_default
    kb = KnowledgeBaseFile.objects.create(
        name="Organization Notes",
        organization=tool_context.organization,
        workspace=tool_context.workspace if in_default_workspace else None,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )
    if not in_default_workspace:
        # Saving under the fixture's context may fill in its workspace.
        KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(workspace=None)
    search.return_value = Found(
        [Passage(SENTENCE, 0.01, "reservoir-notes-file")], Contents()
    )

    result = _search(kb, _no_workspace_context(tool_context))

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    search.assert_called_once()
    assert search.call_args.args[0] == str(kb.id)


def test_deleted_kb_and_inactive_workspace_get_not_found(indexed_kb, search):
    KnowledgeBaseFile.no_workspace_objects.filter(pk=indexed_kb.kb.pk).update(
        deleted=True
    )
    deleted_result = _search(indexed_kb.kb, indexed_kb.member_b)
    assert deleted_result.is_error
    assert deleted_result.error_code == "NOT_FOUND"

    KnowledgeBaseFile.no_workspace_objects.filter(pk=indexed_kb.kb.pk).update(
        deleted=False
    )
    Workspace.no_workspace_objects.filter(pk=indexed_kb.member_b.workspace.pk).update(
        is_active=False
    )
    inactive_result = _search(indexed_kb.kb, indexed_kb.member_b)
    assert inactive_result.is_error
    assert inactive_result.error_code == "NOT_FOUND"
    search.assert_not_called()


def test_organization_wide_context_without_workspace_sees_any_workspace_kb(
    indexed_kb, tool_context, search
):
    context = _no_workspace_context(tool_context, organization_wide=True)

    result = _search(indexed_kb.kb, context)

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    search.assert_called_once()
    assert search.call_args.args[0] == str(indexed_kb.kb.id)


def test_organization_wide_context_works_when_org_has_no_active_default_workspace(
    indexed_kb, tool_context, search
):
    Workspace.no_workspace_objects.filter(
        organization=tool_context.organization, is_default=True
    ).update(is_active=False)

    # Without organization_wide, no active default workspace means no KB visible.
    scoped = _search(indexed_kb.kb, _no_workspace_context(tool_context))
    assert scoped.is_error
    assert scoped.error_code == "NOT_FOUND"

    # With organization_wide, an org-wide caller still sees live KBs in its org.
    org_wide = _search(
        indexed_kb.kb, _no_workspace_context(tool_context, organization_wide=True)
    )
    assert not org_wide.is_error, org_wide.content
    assert SENTENCE in org_wide.content
    search.assert_called_once()


def test_organization_wide_flag_respects_explicit_workspace_and_non_admin_role(
    indexed_kb, tool_context, search
):
    # An explicit workspace always narrows scope even if organization_wide is True.
    with_workspace = ToolContext(
        user=tool_context.user,
        organization=tool_context.organization,
        workspace=indexed_kb.member_a.workspace,
        organization_wide=True,
    )
    narrowed = _search(indexed_kb.kb, with_workspace)
    assert narrowed.is_error
    assert narrowed.error_code == "NOT_FOUND"

    # A non-admin member cannot gain organization-wide visibility via the flag.
    non_admin = ToolContext(
        user=indexed_kb.member_a.user,
        organization=tool_context.organization,
        workspace=None,
        organization_wide=True,
    )
    refused = _search(indexed_kb.kb, non_admin)
    assert refused.is_error
    assert refused.error_code == "NOT_FOUND"
    search.assert_not_called()


def test_organization_wide_context_never_sees_deleted_or_other_org_kb(
    indexed_kb, tool_context, other_organization_kbs, search
):
    context = _no_workspace_context(tool_context, organization_wide=True)

    KnowledgeBaseFile.no_workspace_objects.filter(pk=indexed_kb.kb.pk).update(
        deleted=True
    )
    for kb in (
        indexed_kb.kb,
        other_organization_kbs.no_workspace,
        other_organization_kbs.default_workspace,
    ):
        result = _search(kb, context)
        assert result.is_error
        assert result.error_code == "NOT_FOUND"
        assert SENTENCE not in result.content

    search.assert_not_called()


@pytest.mark.parametrize("kb_name", ["no_workspace", "default_workspace"])
def test_context_without_workspace_gets_not_found_for_other_organization_kb(
    tool_context, other_organization_kbs, search, kb_name
):
    context = _no_workspace_context(tool_context)
    kb = getattr(other_organization_kbs, kb_name)

    result = _search(kb, context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert result.data is None
    assert SENTENCE not in result.content
    search.assert_not_called()


def _default_workspace_kb(tool_context, search):
    assert tool_context.workspace.is_default
    kb = KnowledgeBaseFile.objects.create(
        name="Default Workspace Notes",
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )
    search.return_value = Found(
        [Passage(SENTENCE, 0.01, "reservoir-notes-file")], Contents()
    )
    return kb


def test_member_without_workspace_seated_in_the_default_workspace_sees_its_kb(
    tool_context, search
):
    kb = _default_workspace_kb(tool_context, search)
    member = _member_context(tool_context, tool_context.workspace).user
    context = ToolContext(
        user=member, organization=tool_context.organization, workspace=None
    )

    result = _search(kb, context)

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    search.assert_called_once()


def test_member_without_workspace_and_no_default_workspace_seat_gets_not_found(
    tool_context, search
):
    kb = _default_workspace_kb(tool_context, search)
    member = _member_context(tool_context, _workspace(tool_context, "Seat A")).user
    context = ToolContext(
        user=member, organization=tool_context.organization, workspace=None
    )

    result = _search(kb, context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert SENTENCE not in result.content
    search.assert_not_called()


def test_context_without_user_or_workspace_gets_not_found(tool_context, search):
    kb = _default_workspace_kb(tool_context, search)
    context = ToolContext(
        user=None, organization=tool_context.organization, workspace=None
    )

    result = _search(kb, context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert SENTENCE not in result.content
    search.assert_not_called()


def _named(name, tool_context, workspace, organization=None):
    return KnowledgeBaseFile.objects.create(
        name=name,
        organization=organization or tool_context.organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )


def _search_by(name, context):
    return run_tool(
        "search_knowledge_base", {"query": SENTENCE, "kb_id": name}, context
    )


@pytest.mark.parametrize("name", ["Reservoir Notes", "  reservoir NOTES "])
def test_kb_is_found_by_its_name(indexed_kb, tool_context, search, name):
    """By name as by ID, and the chunks are read with the ID."""
    caller = _member_context(tool_context, indexed_kb.kb.workspace)

    result = _search_by(name, caller)

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    assert result.data["kb_id"] == str(indexed_kb.kb.id)
    assert search.call_args.args[0] == str(indexed_kb.kb.id)


def test_kb_name_of_another_workspace_or_organization_is_not_found(
    indexed_kb, other_organization_kbs, tool_context, search
):
    """A name opens nothing that its ID does not open, and the answer names
    only what the caller can see."""
    workspace_a = _workspace(tool_context, "Workspace of the caller")
    own = _named("Own Notes", tool_context, workspace_a)
    caller = _member_context(tool_context, workspace_a)
    hidden = [
        indexed_kb.kb,
        other_organization_kbs.no_workspace,
        other_organization_kbs.default_workspace,
    ]

    for kb in hidden:
        by_name, by_id = _search_by(kb.name, caller), _search_by(str(kb.id), caller)
        for result, asked in ((by_name, kb.name), (by_id, str(kb.id))):
            assert result.is_error
            assert result.error_code == "NOT_FOUND"
            assert result.data is None
            assert own.name in result.content
            told = result.content.replace(asked, "")
            assert not [k for k in hidden if k.name in told or str(k.id) in told]
    search.assert_not_called()


def test_deleted_kb_is_not_found_by_its_name(tool_context, search):
    kb = _named("Old Notes", tool_context, tool_context.workspace)
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(deleted=True)

    result = _search_by("Old Notes", tool_context)

    assert result.error_code == "NOT_FOUND"
    search.assert_not_called()


def test_context_without_any_access_learns_no_names(indexed_kb, tool_context):
    """A caller who may search nowhere gets no list of names either."""
    workspace_b = indexed_kb.kb.workspace
    member = _member_context(tool_context, workspace_b)
    _named("Default Notes", tool_context, tool_context.workspace)
    context = ToolContext(
        user=member.user, organization=member.organization, workspace=None
    )

    result = _search_by("Default Notes", context)

    assert result.error_code == "NOT_FOUND"
    assert "newest ones" not in result.content


def test_two_kbs_with_one_name_are_both_named_and_none_is_searched(
    tool_context, search
):
    first, second = (
        _named("Handbook", tool_context, tool_context.workspace) for _ in range(2)
    )

    result = _search_by("handbook", tool_context)

    assert not result.is_error
    assert str(first.id) in result.content and str(second.id) in result.content
    assert {m["id"] for m in result.data["matches"]} == {str(first.id), str(second.id)}
    assert result.data["results"] == []
    search.assert_not_called()


def test_more_than_ten_kbs_with_one_name_are_counted(tool_context, search):
    """The newest ten are listed, and the answer says how many are not."""
    made = [_named("Handbook", tool_context, tool_context.workspace) for _ in range(12)]

    result = _search_by("Handbook", tool_context)

    listed = [m["id"] for m in result.data["matches"]]
    assert listed == [str(kb.id) for kb in reversed(made[2:])]
    assert result.data["total_matches"] == 12
    assert "12 knowledge bases are called" in result.content
    assert "and 2 older one(s) with this name" in result.content


def test_exact_spelling_decides_between_two_kbs(tool_context, search):
    _named("handbook", tool_context, tool_context.workspace)
    wanted = _named("Handbook", tool_context, tool_context.workspace)
    result = _search_by("Handbook", tool_context)

    assert result.data["kb_id"] == str(wanted.id)


def test_the_passages_come_as_they_were_found_and_without_a_number(indexed_kb, search):
    """A German question about an English text, or an order number alone, lies as far
    from its answer as an unrelated question. A low number would hide the answer."""
    search.return_value = Found(
        [Passage("near", 0.48, "a"), Passage("further", 0.97, "b")], Contents()
    )

    result = _search(indexed_kb.kb, indexed_kb.member_b)

    assert result.content.index("near\n") < result.content.index("further\n")
    assert "0.03" not in result.content and "0.52" not in result.content
    assert [round(r["score"], 2) for r in result.data["results"]] == [0.52, 0.03]
    assert [r["metadata"] for r in result.data["results"]] == [
        {"file_id": "a"},
        {"file_id": "b"},
    ]
    assert result.data["left_out"] == 0 and "left out" not in result.content
    assert search.call_args.args == (str(indexed_kb.kb.id), SENTENCE, 5)


def test_passages_are_never_cut_and_the_ones_left_out_are_counted(indexed_kb, search):
    """Twenty long ones, as a chat shows them to the model."""
    from ee.falcon_ai.context_manager import ContextManager

    texts = [f"{n:02}" + "x" * 796 + f"{n:02}" for n in range(20)]
    # The sentences on files take their room from the passages, not from the limit.
    contents = Contents(ready=("a",), in_work=1, failed=("n" * 500,) * 9)
    search.return_value = Found([Passage(text, 0.5, "a") for text in texts], contents)
    asked = {"query": "q" * 5_000, "kb_id": str(indexed_kb.kb.id), "top_k": 20}

    result = run_tool("search_knowledge_base", asked, indexed_kb.member_b)

    shown = ContextManager.truncate_result(
        SimpleNamespace(MAX_RESULT_CHARS=ContextManager.MAX_RESULT_CHARS),
        result.content,
    )
    assert shown == result.content
    whole = [text for text in texts if text in shown]
    assert whole == texts[: len(whole)] and len(whole) >= 5
    assert shown.count("x" * 50 + "x") and shown.count("### Passage") == len(whole)
    assert f"{20 - len(whole)} more did not fit here and were left out" in shown
    assert result.data["left_out"] == 20 - len(whole)
    assert len(result.data["results"]) == len(whole)


def test_a_base_without_text_and_a_failed_search_are_told_apart(indexed_kb, search):
    search.return_value = Found([], Contents())
    empty = _search(indexed_kb.kb, indexed_kb.member_b)
    search.side_effect = ConnectionError("http://store:9000 refused")
    failed = _search(indexed_kb.kb, indexed_kb.member_b)

    assert not empty.is_error
    assert empty.content == kb_search.NOTHING_TO_READ
    assert empty.data["results"] == []
    assert failed.is_error and failed.error_code == "KB_SEARCH_ERROR"
    assert kb_search.NOT_SEARCHED in failed.content
    assert "store" not in failed.content


def test_what_to_do_with_a_result_stands_in_the_description(
    indexed_kb, tool_context, search
):
    """A chat tells the model to follow nothing that stands inside a result."""
    for _ in range(2):
        _named("Handbook", tool_context, tool_context.workspace)
    search.return_value = Found([Passage("a passage", 0.5, "a")], Contents())
    results = [
        _search(indexed_kb.kb, indexed_kb.member_b),
        _search_by("Handbook", tool_context),
    ]
    search.return_value = Found([], Contents())
    results.append(_search(indexed_kb.kb, indexed_kb.member_b))
    search.side_effect = ConnectionError()
    results.append(_search(indexed_kb.kb, indexed_kb.member_b))

    rules = ("once more", "ask the user", "as a source", "find it there", "tell the")
    for rule in rules:
        assert rule in KBSearchTool.description
        for result in results:
            assert rule not in result.content.lower()


def test_a_base_that_is_still_being_read_in_says_how_far_it_is(indexed_kb, search):
    contents = Contents(ready=("a",), in_work=2)
    still = "The knowledge base is still being read in: 1 of 3 files is ready."

    search.return_value = Found([Passage("a passage", 0.5, "a")], contents)
    some = _search(indexed_kb.kb, indexed_kb.member_b)
    search.return_value = Found([], Contents(in_work=3))
    nothing = _search(indexed_kb.kb, indexed_kb.member_b)

    assert still in some.content and "a passage" in some.content
    assert some.data["still_reading"] == still
    assert "0 of 3 files are ready" in nothing.content
    # Not "no text": nobody knows that yet.
    assert kb_search.NOTHING_TO_READ not in nothing.content


@pytest.mark.parametrize("passages", [[Passage("a passage", 0.5, "a")], []])
def test_files_that_could_not_be_read_are_named(indexed_kb, search, passages):
    search.return_value = Found(passages, Contents(ready=("a",), failed=("scan.pdf",)))

    result = _search(indexed_kb.kb, indexed_kb.member_b)

    missing = "Not searched, because it could not be read in: scan.pdf."
    assert missing in result.content and result.data["missing"] == missing
    assert result.data["still_reading"] == ""


def test_passages_from_before_the_signs_were_kept_are_marked(indexed_kb, search):
    search.return_value = Found(
        [
            Passage("Discount < 5%", 0.4, "a"),
            Passage("Discount 5", 0.5, "b", exact=False),
        ],
        Contents(ready=("a", "b")),
    )

    result = _search(indexed_kb.kb, indexed_kb.member_b)

    assert "### Passage 1\nDiscount < 5%" in result.content
    assert "### Passage 2 *\nDiscount 5" in result.content
    assert kb_search.SIGNS_MISSING in result.content
