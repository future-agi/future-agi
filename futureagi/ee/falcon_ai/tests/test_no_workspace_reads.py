"""Falcon reads from a request that resolved an organization but no workspace.

Without a workspace, a member reads none of the organization's workspace rows:
conversation, message and memory lookups return nothing or 404, and the skill
list keeps only skills with no workspace (builtins and organization-level
skills). Organization Admins and Owners read every workspace of the
organization. A request with a workspace reads that workspace's rows.

Creating, changing and deleting memories and skills needs a workspace of the
organization, for Admins too. A workspace of another organization is refused by
every memory and skill view.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.falcon_ai.models import Conversation, FalconMemory, Message, Skill
from ee.falcon_ai.views import (
    ConversationDetailView,
    ConversationListView,
    MessageFeedbackView,
    StreamStatusView,
)
from ee.falcon_ai.views_memory import MemoryDeleteView, MemoryListView
from ee.falcon_ai.views_skills import SkillDetailView, SkillListView
from ee.falcon_ai.workspace_scope import scoped_workspace
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db


def _workspace(organization, creator, label):
    return Workspace.objects.create(
        name=f"Synthetic {label} {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


def _org_user(organization, level, role, workspaces=()):
    """Synthetic organization user with access to ``workspaces`` only."""
    user = User.objects.create_user(
        email=f"falcon-scope-{uuid.uuid4().hex[:8]}@example.invalid",
        password="Synthetic-scope-password-1",
        name="Synthetic Scope User",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    for workspace in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _call(view, user, organization, workspace, *, method="get", data=None, **kw):
    """Call ``view`` as authentication leaves a request: this organization and
    workspace on the request and in the request context."""
    clear_workspace_context()
    factory = getattr(APIRequestFactory(), method)
    if data is None:
        request = factory("/falcon-ai/")
    else:
        request = factory("/falcon-ai/", data, format="json")
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        return view(request, **kw)
    finally:
        clear_workspace_context()


def _ids(rows):
    return {str(row["id"]) for row in rows}


@pytest.fixture
def scope(organization, user):
    """Two workspaces of one organization and three of its users."""
    workspace_a = _workspace(organization, user, "Falcon A")
    workspace_b = _workspace(organization, user, "Falcon B")
    return SimpleNamespace(
        org=organization,
        a=workspace_a,
        b=workspace_b,
        member=_org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER),
        member_of_b=_org_user(
            organization,
            Level.MEMBER,
            OrganizationRoles.MEMBER,
            (workspace_b,),
        ),
        admin=_org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN),
    )


@pytest.fixture
def stream_buffer(monkeypatch):
    """Stream status without Redis: no stream is recorded."""
    buffer = MagicMock()
    buffer.return_value.get_status.return_value = None
    monkeypatch.setattr("ee.falcon_ai.stream_buffer.StreamBuffer", buffer)
    return buffer


def _conversation(owner, organization, workspace):
    return Conversation.no_workspace_objects.create(
        user=owner,
        organization=organization,
        workspace=workspace,
        title="Synthetic conversation",
    )


def _reply(conversation):
    return Message.no_workspace_objects.create(
        conversation=conversation, role="assistant", content="synthetic reply"
    )


def _conversation_reads(scope, user, workspace, conversation, message):
    org = scope.org
    return SimpleNamespace(
        listed=_call(ConversationListView.as_view(), user, org, workspace),
        detail=_call(
            ConversationDetailView.as_view(),
            user,
            org,
            workspace,
            conversation_id=conversation.id,
        ),
        stream=_call(
            StreamStatusView.as_view(),
            user,
            org,
            workspace,
            conversation_id=conversation.id,
        ),
        feedback=_call(
            MessageFeedbackView.as_view(),
            user,
            org,
            workspace,
            method="post",
            data={"feedback": "thumbs_up"},
            message_id=message.id,
        ),
    )


class TestConversationsWithoutWorkspace:
    def test_member_without_workspace_reads_no_conversation(self, scope, stream_buffer):
        in_a = _conversation(scope.member, scope.org, scope.a)
        _conversation(scope.member, scope.org, scope.b)
        message = _reply(in_a)

        reads = _conversation_reads(scope, scope.member, None, in_a, message)

        assert reads.listed.status_code == status.HTTP_200_OK
        assert reads.listed.data["results"] == []
        assert reads.listed.data["total"] == 0
        assert reads.detail.status_code == status.HTTP_404_NOT_FOUND
        assert reads.stream.status_code == status.HTTP_404_NOT_FOUND
        assert reads.feedback.status_code == status.HTTP_404_NOT_FOUND
        message.refresh_from_db()
        assert message.feedback == ""
        stream_buffer.assert_not_called()

    def test_admin_without_workspace_reads_conversations_of_every_workspace(
        self, scope, stream_buffer
    ):
        in_a = _conversation(scope.admin, scope.org, scope.a)
        in_b = _conversation(scope.admin, scope.org, scope.b)
        message = _reply(in_b)

        reads = _conversation_reads(scope, scope.admin, None, in_b, message)

        assert reads.listed.status_code == status.HTTP_200_OK
        assert _ids(reads.listed.data["results"]) == {str(in_a.id), str(in_b.id)}
        assert reads.detail.status_code == status.HTTP_200_OK
        assert str(reads.detail.data["result"]["id"]) == str(in_b.id)
        assert reads.stream.status_code == status.HTTP_200_OK
        assert reads.stream.data["result"] == {"stream_status": "none"}
        assert reads.feedback.status_code == status.HTTP_200_OK
        message.refresh_from_db()
        assert message.feedback == "thumbs_up"

    def test_member_with_workspace_reads_only_that_workspace(
        self, scope, stream_buffer
    ):
        in_a = _conversation(scope.member_of_b, scope.org, scope.a)
        in_b = _conversation(scope.member_of_b, scope.org, scope.b)
        message_a = _reply(in_a)
        message_b = _reply(in_b)

        other = _conversation_reads(scope, scope.member_of_b, scope.b, in_a, message_a)
        own = _conversation_reads(scope, scope.member_of_b, scope.b, in_b, message_b)

        assert own.listed.status_code == status.HTTP_200_OK
        assert _ids(own.listed.data["results"]) == {str(in_b.id)}
        assert own.detail.status_code == status.HTTP_200_OK
        assert own.stream.status_code == status.HTTP_200_OK
        assert own.feedback.status_code == status.HTTP_200_OK
        assert other.detail.status_code == status.HTTP_404_NOT_FOUND
        assert other.stream.status_code == status.HTTP_404_NOT_FOUND
        assert other.feedback.status_code == status.HTTP_404_NOT_FOUND
        message_a.refresh_from_db()
        assert message_a.feedback == ""


@pytest.fixture
def memories(scope):
    return tuple(
        FalconMemory.no_workspace_objects.create(
            organization=scope.org,
            workspace=workspace,
            key="synthetic_note",
            value=f"synthetic note {label}",
            created_by=scope.admin,
        )
        for label, workspace in (("a", scope.a), ("b", scope.b))
    )


def _memory_exists(memory):
    return FalconMemory.no_workspace_objects.filter(id=memory.id).exists()


class TestMemoriesWithoutWorkspace:
    def test_member_without_workspace_reads_no_memory(self, scope, memories):
        memory_a, _ = memories

        listed = _call(MemoryListView.as_view(), scope.member, scope.org, None)
        deleted = _call(
            MemoryDeleteView.as_view(),
            scope.member,
            scope.org,
            None,
            method="delete",
            memory_id=memory_a.id,
        )

        assert listed.status_code == status.HTTP_200_OK
        assert listed.data["results"] == []
        assert deleted.status_code == status.HTTP_404_NOT_FOUND
        assert _memory_exists(memory_a)

    def test_admin_without_workspace_reads_memories_of_every_workspace(
        self, scope, memories
    ):
        listed = _call(MemoryListView.as_view(), scope.admin, scope.org, None)

        assert listed.status_code == status.HTTP_200_OK
        assert _ids(listed.data["results"]) == {str(m.id) for m in memories}

    def test_member_with_workspace_reads_only_that_workspace(self, scope, memories):
        memory_a, memory_b = memories
        member = scope.member_of_b

        listed = _call(MemoryListView.as_view(), member, scope.org, scope.b)
        deleted = _call(
            MemoryDeleteView.as_view(),
            member,
            scope.org,
            scope.b,
            method="delete",
            memory_id=memory_a.id,
        )

        assert listed.status_code == status.HTTP_200_OK
        assert _ids(listed.data["results"]) == {str(memory_b.id)}
        assert deleted.status_code == status.HTTP_404_NOT_FOUND
        assert _memory_exists(memory_a)


@pytest.fixture
def skills(scope):
    """A builtin, an organization-level skill and one skill per workspace."""
    # No request context while saving: a context workspace would be assigned
    # to the rows that must have none.
    clear_workspace_context()

    def make(organization, workspace, label, *, is_builtin=False):
        return Skill.objects.create(
            organization=organization,
            workspace=workspace,
            name=f"Synthetic {label} skill",
            slug=f"synthetic-{label}-{uuid.uuid4().hex[:8]}",
            instructions="synthetic skill instructions",
            is_builtin=is_builtin,
        )

    made = SimpleNamespace(
        builtin=make(None, None, "builtin", is_builtin=True),
        org_level=make(scope.org, None, "org-level"),
        a=make(scope.org, scope.a, "workspace-a"),
        b=make(scope.org, scope.b, "workspace-b"),
    )
    assert made.builtin.workspace_id is None
    assert made.org_level.workspace_id is None
    return made


def _slugs(response):
    return {row["slug"] for row in response.data["results"]}


def _skill_detail(user, organization, workspace, skill):
    return _call(
        SkillDetailView.as_view(),
        user,
        organization,
        workspace,
        skill_id=skill.id,
    )


class TestSkillsWithoutWorkspace:
    def test_member_without_workspace_sees_only_skills_without_workspace(
        self, scope, skills
    ):
        listed = _call(SkillListView.as_view(), scope.member, scope.org, None)
        detail_a = _skill_detail(scope.member, scope.org, None, skills.a)
        detail_org = _skill_detail(scope.member, scope.org, None, skills.org_level)

        assert listed.status_code == status.HTTP_200_OK
        slugs = _slugs(listed)
        assert {skills.builtin.slug, skills.org_level.slug} <= slugs
        assert skills.a.slug not in slugs
        assert skills.b.slug not in slugs
        assert detail_a.status_code == status.HTTP_404_NOT_FOUND
        assert detail_org.status_code == status.HTTP_200_OK
        assert detail_org.data["result"]["slug"] == skills.org_level.slug

    def test_admin_without_workspace_sees_skills_of_every_workspace(
        self, scope, skills
    ):
        listed = _call(SkillListView.as_view(), scope.admin, scope.org, None)
        detail_b = _skill_detail(scope.admin, scope.org, None, skills.b)

        assert listed.status_code == status.HTTP_200_OK
        expected = {
            skills.builtin.slug,
            skills.org_level.slug,
            skills.a.slug,
            skills.b.slug,
        }
        assert expected <= _slugs(listed)
        assert detail_b.status_code == status.HTTP_200_OK
        assert detail_b.data["result"]["slug"] == skills.b.slug

    def test_member_with_workspace_sees_that_workspace_and_shared_skills(
        self, scope, skills
    ):
        member = scope.member_of_b

        listed = _call(SkillListView.as_view(), member, scope.org, scope.b)
        detail_a = _skill_detail(member, scope.org, scope.b, skills.a)
        detail_b = _skill_detail(member, scope.org, scope.b, skills.b)

        assert listed.status_code == status.HTTP_200_OK
        slugs = _slugs(listed)
        assert {skills.builtin.slug, skills.org_level.slug, skills.b.slug} <= slugs
        assert skills.a.slug not in slugs
        assert detail_a.status_code == status.HTTP_404_NOT_FOUND
        assert detail_b.status_code == status.HTTP_200_OK


_NEW_MEMORY = {"key": "synthetic_new_note", "value": "synthetic new note"}
_NEW_SKILL = {
    "name": "Synthetic new skill",
    "instructions": "synthetic skill instructions",
    "trigger_phrases": ["synthetic trigger"],
}
_RENAME = {"name": "Synthetic renamed skill"}


def _writes(user, organization, workspace, memory, skill):
    """Every memory and skill write, as ``user`` with this workspace."""
    return {
        "memory create": _call(
            MemoryListView.as_view(),
            user,
            organization,
            workspace,
            method="post",
            data=_NEW_MEMORY,
        ),
        "memory delete": _call(
            MemoryDeleteView.as_view(),
            user,
            organization,
            workspace,
            method="delete",
            memory_id=memory.id,
        ),
        "skill create": _call(
            SkillListView.as_view(),
            user,
            organization,
            workspace,
            method="post",
            data=_NEW_SKILL,
        ),
        "skill change": _call(
            SkillDetailView.as_view(),
            user,
            organization,
            workspace,
            method="patch",
            data=_RENAME,
            skill_id=skill.id,
        ),
        "skill delete": _call(
            SkillDetailView.as_view(),
            user,
            organization,
            workspace,
            method="delete",
            skill_id=skill.id,
        ),
    }


def _assert_nothing_written(memory, skill):
    assert _memory_exists(memory)
    assert not FalconMemory.no_workspace_objects.filter(key=_NEW_MEMORY["key"]).exists()
    skill.refresh_from_db()
    assert skill.name != _RENAME["name"]
    assert not Skill.no_workspace_objects.filter(name=_NEW_SKILL["name"]).exists()


class TestWritesWithoutWorkspace:
    def test_admin_without_workspace_writes_nothing(self, scope, memories, skills):
        memory_a, _ = memories

        responses = _writes(scope.admin, scope.org, None, memory_a, skills.org_level)

        for write, response in responses.items():
            assert response.status_code == status.HTTP_403_FORBIDDEN, write
        _assert_nothing_written(memory_a, skills.org_level)

    def test_member_without_workspace_changes_no_skill(self, scope, memories, skills):
        # The member can read the organization-level skill without a
        # workspace, but changing it needs one.
        memory_a, _ = memories

        responses = _writes(scope.member, scope.org, None, memory_a, skills.org_level)

        assert responses["memory delete"].status_code == status.HTTP_404_NOT_FOUND
        for write in ("memory create", "skill create", "skill change", "skill delete"):
            assert responses[write].status_code == status.HTTP_403_FORBIDDEN, write
        _assert_nothing_written(memory_a, skills.org_level)


@pytest.fixture
def foreign_workspace(scope):
    """A workspace of another organization."""
    other = Organization.objects.create(
        name=f"Synthetic other organization {uuid.uuid4().hex[:8]}"
    )
    return _workspace(other, scope.admin, "foreign")


class TestScopedWorkspace:
    def test_workspace_of_the_organization_is_returned(self, scope):
        context = SimpleNamespace(organization=scope.org, workspace=scope.a)

        assert scoped_workspace(context) == scope.a

    def test_workspace_of_another_organization_is_refused(
        self, scope, foreign_workspace
    ):
        context = SimpleNamespace(organization=scope.org, workspace=foreign_workspace)

        assert scoped_workspace(context) is None

    def test_missing_organization_or_workspace_is_refused(self, scope):
        assert (
            scoped_workspace(SimpleNamespace(organization=None, workspace=scope.a))
            is None
        )
        assert (
            scoped_workspace(SimpleNamespace(organization=scope.org, workspace=None))
            is None
        )
        assert scoped_workspace(SimpleNamespace()) is None


class TestWorkspaceOfAnotherOrganization:
    @pytest.mark.parametrize("who", ["member", "admin"])
    def test_every_view_refuses_it(
        self, scope, memories, skills, foreign_workspace, who
    ):
        user = getattr(scope, who)
        memory_a, _ = memories

        reads = {
            "memory list": _call(
                MemoryListView.as_view(), user, scope.org, foreign_workspace
            ),
            "skill list": _call(
                SkillListView.as_view(), user, scope.org, foreign_workspace
            ),
            "skill detail": _skill_detail(
                user, scope.org, foreign_workspace, skills.org_level
            ),
        }
        writes = _writes(user, scope.org, foreign_workspace, memory_a, skills.a)

        for name, response in {**reads, **writes}.items():
            assert response.status_code == status.HTTP_403_FORBIDDEN, name
        _assert_nothing_written(memory_a, skills.a)
