"""KB search is limited to knowledge bases the caller's workspace can see.

Retrieval is scoped by the authenticated organization, and the knowledge base
itself must be visible from the caller's workspace before any chunk is read.
"""

import sys
import uuid
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from ai_tools.tools.web import kb_search
from ai_tools.tools.web.kb_search import KBSearchInput, KBSearchTool
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from tfc.constants.levels import Level

SENTENCE = "The blue heron nests beside the north reservoir every spring."


@pytest.fixture
def embedding_manager(monkeypatch):
    """Replace the lazy embedding import without loading models or services."""
    module_name = "agentic_eval.core.embeddings.embedding_manager"
    module = ModuleType(module_name)
    manager = MagicMock()
    manager.db_client.execute_read.return_value = [(0,)]
    module.EmbeddingManager = MagicMock(return_value=manager)
    monkeypatch.setitem(sys.modules, module_name, module)
    return manager


@pytest.mark.parametrize(
    "organization_id",
    ["org-current", UUID("12345678-1234-5678-1234-567812345678")],
)
@pytest.mark.parametrize("has_results", [True, False])
def test_kb_search_scopes_retrieval_by_tool_context_org(
    embedding_manager, monkeypatch, organization_id, has_results
):
    monkeypatch.setattr(kb_search, "kb_visible_to_context", lambda *args: True)
    context = ToolContext(
        user=SimpleNamespace(id="user-current"),
        organization=SimpleNamespace(id=organization_id),
        workspace=SimpleNamespace(id="workspace-current"),
    )
    chunks = (
        [{"chunk_text": "Relevant content", "score": 0.9, "metadata": {}}]
        if has_results
        else []
    )
    embedding_manager.retrieve_rag_based_examples.return_value = chunks
    params = KBSearchInput(query="Find relevant content", kb_id="kb-requested", top_k=3)

    result = KBSearchTool().execute(params, context)

    embedding_manager.retrieve_rag_based_examples.assert_called_once_with(
        query=params.query,
        table_name="syn",
        eval_id=params.kb_id,
        meta_data_col="chunk_text",
        input_type="text",
        top_k=3,
        threshold=kb_search.ANY_DISTANCE,
        filter_by={"organization_id": str(organization_id)},
    )
    assert not result.is_error
    assert result.data == {
        "query": params.query,
        "kb_id": params.kb_id,
        "results": chunks,
    }
    if has_results:
        assert "Relevant content" in result.content
        assert kb_search.CLOSEST_PIECES in result.content
    else:
        assert result.content == kb_search.NOTHING_TO_READ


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
def indexed_kb(tool_context, embedding_manager):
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
    embedding_manager.retrieve_rag_based_examples.return_value = [
        {
            "chunk_text": SENTENCE,
            "score": 0.99,
            "metadata": {"file_id": "reservoir-notes-file", "chunk_id": "chunk-0"},
        }
    ]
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


def test_member_of_another_workspace_gets_not_found(indexed_kb, embedding_manager):
    result = _search(indexed_kb.kb, indexed_kb.member_a)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert result.data is None
    assert SENTENCE not in result.content
    assert "Reservoir Notes" not in result.content
    assert "reservoir-notes-file" not in result.content
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


def test_member_of_the_kb_workspace_gets_the_document(indexed_kb, embedding_manager):
    result = _search(indexed_kb.kb, indexed_kb.member_b)

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    assert [row["chunk_text"] for row in result.data["results"]] == [SENTENCE]
    embedding_manager.retrieve_rag_based_examples.assert_called_once()
    _, kwargs = embedding_manager.retrieve_rag_based_examples.call_args
    organization_id = str(indexed_kb.member_b.organization_id)
    assert kwargs["eval_id"] == str(indexed_kb.kb.id)
    assert kwargs["filter_by"] == {"organization_id": organization_id}


def test_same_kb_and_query_differ_only_by_caller_workspace(
    indexed_kb, embedding_manager
):
    denied = _search(indexed_kb.kb, indexed_kb.member_a)
    allowed = _search(indexed_kb.kb, indexed_kb.member_b)

    assert denied.error_code == "NOT_FOUND"
    assert SENTENCE not in denied.content
    assert not allowed.is_error, allowed.content
    assert SENTENCE in allowed.content
    assert embedding_manager.retrieve_rag_based_examples.call_count == 1


@pytest.mark.parametrize(
    "kb_id",
    ["not-a-uuid", "87654321-4321-8765-4321-876543218765"],
    ids=["malformed", "unknown"],
)
def test_unknown_kb_id_gets_not_found(tool_context, embedding_manager, kb_id):
    result = run_tool(
        "search_knowledge_base",
        {"query": SENTENCE, "kb_id": kb_id},
        tool_context,
    )

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


@pytest.fixture
def other_organization_kbs(tool_context, embedding_manager):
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
    embedding_manager.retrieve_rag_based_examples.return_value = [
        {"chunk_text": SENTENCE, "score": 0.99, "metadata": {}}
    ]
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
    tool_context, other_organization_kbs, embedding_manager, kb_name
):
    assert tool_context.workspace.is_default
    kb = getattr(other_organization_kbs, kb_name)

    result = _search(kb, tool_context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert result.data is None
    assert SENTENCE not in result.content
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


def test_context_without_workspace_gets_not_found_for_another_workspaces_kb(
    indexed_kb, tool_context, embedding_manager
):
    """A caller that names no workspace does not see every workspace of its
    organization: the KB in non-default workspace B is not found."""
    context = _no_workspace_context(tool_context)

    result = _search(indexed_kb.kb, context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert result.data is None
    assert SENTENCE not in result.content
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


@pytest.mark.parametrize("in_default_workspace", [False, True])
def test_context_without_workspace_sees_what_the_default_workspace_sees(
    tool_context, embedding_manager, in_default_workspace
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
    embedding_manager.retrieve_rag_based_examples.return_value = [
        {"chunk_text": SENTENCE, "score": 0.99, "metadata": {}}
    ]

    result = _search(kb, _no_workspace_context(tool_context))

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    embedding_manager.retrieve_rag_based_examples.assert_called_once()
    _, kwargs = embedding_manager.retrieve_rag_based_examples.call_args
    organization_id = str(tool_context.organization_id)
    assert kwargs["eval_id"] == str(kb.id)
    assert kwargs["filter_by"] == {"organization_id": organization_id}


def test_deleted_kb_and_inactive_workspace_get_not_found(indexed_kb, embedding_manager):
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
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


def test_organization_wide_context_without_workspace_sees_any_workspace_kb(
    indexed_kb, tool_context, embedding_manager
):
    context = _no_workspace_context(tool_context, organization_wide=True)

    result = _search(indexed_kb.kb, context)

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    embedding_manager.retrieve_rag_based_examples.assert_called_once()
    _, kwargs = embedding_manager.retrieve_rag_based_examples.call_args
    assert kwargs["eval_id"] == str(indexed_kb.kb.id)
    assert kwargs["filter_by"] == {"organization_id": str(tool_context.organization_id)}


def test_organization_wide_context_works_when_org_has_no_active_default_workspace(
    indexed_kb, tool_context, embedding_manager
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
    embedding_manager.retrieve_rag_based_examples.assert_called_once()


def test_organization_wide_flag_respects_explicit_workspace_and_non_admin_role(
    indexed_kb, tool_context, embedding_manager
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
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


def test_organization_wide_context_never_sees_deleted_or_other_org_kb(
    indexed_kb, tool_context, other_organization_kbs, embedding_manager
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

    embedding_manager.retrieve_rag_based_examples.assert_not_called()


@pytest.mark.parametrize("kb_name", ["no_workspace", "default_workspace"])
def test_context_without_workspace_gets_not_found_for_other_organization_kb(
    tool_context, other_organization_kbs, embedding_manager, kb_name
):
    context = _no_workspace_context(tool_context)
    kb = getattr(other_organization_kbs, kb_name)

    result = _search(kb, context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert result.data is None
    assert SENTENCE not in result.content
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


def _default_workspace_kb(tool_context, embedding_manager):
    assert tool_context.workspace.is_default
    kb = KnowledgeBaseFile.objects.create(
        name="Default Workspace Notes",
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )
    embedding_manager.retrieve_rag_based_examples.return_value = [
        {"chunk_text": SENTENCE, "score": 0.99, "metadata": {}}
    ]
    return kb


def test_member_without_workspace_seated_in_the_default_workspace_sees_its_kb(
    tool_context, embedding_manager
):
    kb = _default_workspace_kb(tool_context, embedding_manager)
    member = _member_context(tool_context, tool_context.workspace).user
    context = ToolContext(
        user=member, organization=tool_context.organization, workspace=None
    )

    result = _search(kb, context)

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    embedding_manager.retrieve_rag_based_examples.assert_called_once()


def test_member_without_workspace_and_no_default_workspace_seat_gets_not_found(
    tool_context, embedding_manager
):
    kb = _default_workspace_kb(tool_context, embedding_manager)
    member = _member_context(tool_context, _workspace(tool_context, "Seat A")).user
    context = ToolContext(
        user=member, organization=tool_context.organization, workspace=None
    )

    result = _search(kb, context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert SENTENCE not in result.content
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


def test_context_without_user_or_workspace_gets_not_found(
    tool_context, embedding_manager
):
    kb = _default_workspace_kb(tool_context, embedding_manager)
    context = ToolContext(
        user=None, organization=tool_context.organization, workspace=None
    )

    result = _search(kb, context)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert SENTENCE not in result.content
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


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
def test_kb_is_found_by_its_name(indexed_kb, tool_context, embedding_manager, name):
    """By name as by ID, and the chunks are read with the ID."""
    caller = _member_context(tool_context, indexed_kb.kb.workspace)

    result = _search_by(name, caller)

    assert not result.is_error, result.content
    assert SENTENCE in result.content
    assert result.data["kb_id"] == str(indexed_kb.kb.id)
    _, kwargs = embedding_manager.retrieve_rag_based_examples.call_args
    assert kwargs["eval_id"] == str(indexed_kb.kb.id)


def test_kb_name_of_another_workspace_or_organization_is_not_found(
    indexed_kb, other_organization_kbs, tool_context, embedding_manager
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
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


def test_deleted_kb_is_not_found_by_its_name(tool_context, embedding_manager):
    kb = _named("Old Notes", tool_context, tool_context.workspace)
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(deleted=True)

    result = _search_by("Old Notes", tool_context)

    assert result.error_code == "NOT_FOUND"
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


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
    tool_context, embedding_manager
):
    first, second = (
        _named("Handbook", tool_context, tool_context.workspace) for _ in range(2)
    )

    result = _search_by("handbook", tool_context)

    assert not result.is_error
    assert str(first.id) in result.content and str(second.id) in result.content
    assert "Ask the user" in result.content
    assert {m["id"] for m in result.data["matches"]} == {str(first.id), str(second.id)}
    assert result.data["results"] == []
    embedding_manager.retrieve_rag_based_examples.assert_not_called()


def test_more_than_ten_kbs_with_one_name_are_counted(tool_context, embedding_manager):
    """The newest ten are listed, and the answer says how many are not."""
    made = [_named("Handbook", tool_context, tool_context.workspace) for _ in range(12)]

    result = _search_by("Handbook", tool_context)

    listed = [m["id"] for m in result.data["matches"]]
    assert listed == [str(kb.id) for kb in reversed(made[2:])]
    assert result.data["total_matches"] == 12
    assert "12 knowledge bases are called" in result.content
    assert "and 2 older one(s) with this name" in result.content


def test_exact_spelling_decides_between_two_kbs(tool_context, embedding_manager):
    _named("handbook", tool_context, tool_context.workspace)
    wanted = _named("Handbook", tool_context, tool_context.workspace)
    embedding_manager.retrieve_rag_based_examples.return_value = []

    result = _search_by("Handbook", tool_context)

    assert result.data["kb_id"] == str(wanted.id)


def test_the_nearest_piece_comes_first_and_a_far_one_is_still_shown(
    indexed_kb, tool_context, embedding_manager
):
    """The store answers with distances. A German question about an English text, or
    an order number alone, lies as far from its answer as an unrelated question."""
    embedding_manager.retrieve_rag_based_examples.return_value = [
        {"similarity": distance, "metadata": {"chunk_text": text}}
        for distance, text in ((0.48, "near"), (0.97, "further"))
    ]
    caller = _member_context(tool_context, indexed_kb.kb.workspace)

    result = _search(indexed_kb.kb, caller)

    assert [round(r["score"], 2) for r in result.data["results"]] == [0.52, 0.03]
    assert result.content.index("near\n") < result.content.index("further\n")
    # A low number would tell the reader to skip a piece that holds the answer.
    assert "0.03" not in result.content and "0.52" not in result.content
    _, kwargs = embedding_manager.retrieve_rag_based_examples.call_args
    assert kwargs["threshold"] == 2


@pytest.mark.parametrize("found", [[], None])
@pytest.mark.parametrize("pieces", [[(3,)], ConnectionError("http://store:9000")])
def test_a_search_that_failed_is_not_one_that_found_nothing(
    indexed_kb, tool_context, embedding_manager, found, pieces
):
    """The retrieval hides its errors. A base that has pieces always shows some."""
    embedding_manager.retrieve_rag_based_examples.return_value = found
    embedding_manager.db_client.execute_read.side_effect = [pieces]
    caller = _member_context(tool_context, indexed_kb.kb.workspace)

    result = _search(indexed_kb.kb, caller)

    _, params = embedding_manager.db_client.execute_read.call_args.args
    assert params == {"kb_id": str(indexed_kb.kb.id)}
    assert result.is_error and result.error_code == "KB_SEARCH_ERROR"
    assert kb_search.NOT_SEARCHED in result.content
    assert "store" not in result.content
