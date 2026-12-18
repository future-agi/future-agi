"""Resolve experiment references before any snapshot, metric or config write."""

import uuid as _uuid

from django.db.models import Q
from django.http import Http404

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptVersion

import importlib as _importlib

_ws_scope_mod = _importlib.import_module("model_hub.utils.workspace_scope")
_explicit_ws_filter = getattr(_ws_scope_mod, "explicit_workspace_filter", None)
_kb_id_for = getattr(_ws_scope_mod, "knowledge_base_id_for", None)
if _explicit_ws_filter is not None and _kb_id_for is not None:
    explicit_workspace_filter = _explicit_ws_filter
    knowledge_base_id_for = _kb_id_for
else:
    from model_hub.models.develop_dataset import KnowledgeBaseFile as _KBFile
    from tfc.utils.tenant_scope import workspace_scope_q as _workspace_scope_q
    from tfc.utils.workspace_scope import workspace_scope_is_empty as _ws_empty

    def explicit_workspace_filter(workspace, field_name="workspace"):
        if _ws_empty():
            return Q(pk__in=[])
        return _workspace_scope_q(workspace, field_name)

    def knowledge_base_id_for(organization, workspace, kb_id):
        try:
            kb_uuid = _uuid.UUID(str(kb_id))
        except (TypeError, ValueError, AttributeError):
            return None
        if organization is None:
            return None
        qs = _KBFile.no_workspace_objects.filter(
            explicit_workspace_filter(workspace),
            organization=organization,
            deleted=False,
        )
        return kb_uuid if qs.filter(id=kb_uuid).exists() else None


def eval_templates_for(organization, workspace):
    if organization is None:
        return EvalTemplate.no_workspace_objects.none()
    return EvalTemplate.no_workspace_objects.filter(
        (Q(organization=organization) & explicit_workspace_filter(workspace))
        | Q(owner=OwnerChoices.SYSTEM.value, organization__isnull=True),
        deleted=False,
    )


def eval_template_for(organization, workspace, template_id):
    template = (
        eval_templates_for(organization, workspace).filter(id=template_id).first()
    )
    if template is None:
        raise Http404("Eval template not found")
    return template


def validate_eval_references(entries, organization, workspace):
    """Validate the entire batch before a caller changes even its first row."""
    for entry in entries:
        eval_template_for(organization, workspace, entry["template_id"])
        if (
            entry.get("kb_id")
            and knowledge_base_id_for(organization, workspace, entry["kb_id"]) is None
        ):
            raise Http404("Knowledge base not found")


def prompt_version_for(organization, workspace, prompt_id, version_id):
    if organization is None:
        raise Http404("Prompt version not found")
    version = (
        PromptVersion.no_workspace_objects.filter(
            explicit_workspace_filter(workspace, "original_template__workspace"),
            id=version_id,
            original_template_id=prompt_id,
            original_template__organization=organization,
            original_template__deleted=False,
            deleted=False,
        )
        .select_related("original_template")
        .first()
    )
    if version is None:
        raise Http404("Prompt version not found")
    return version


def agent_version_for(organization, workspace, agent_id, version_id):
    from agent_playground.models.graph_version import GraphVersion

    if organization is None:
        raise Http404("Agent version not found")
    version = (
        GraphVersion.no_workspace_objects.filter(
            explicit_workspace_filter(workspace, "graph__workspace"),
            id=version_id,
            graph_id=agent_id,
            graph__organization=organization,
            graph__deleted=False,
            deleted=False,
        )
        .select_related("graph")
        .first()
    )
    if version is None:
        raise Http404("Agent version not found")
    return version


def voice_references_for(
    organization, workspace, agent_definition_id, scenario_id=None
):
    """404 unless the voice agent definition (and scenario) are in this workspace."""
    from simulate.models.agent_definition import AgentDefinition
    from simulate.models.scenarios import Scenarios

    if organization is None:
        raise Http404("Voice agent not found")
    if not AgentDefinition.objects.filter(
        explicit_workspace_filter(workspace),
        pk=agent_definition_id,
        organization=organization,
        deleted=False,
    ).exists():
        raise Http404("Voice agent not found")
    if (
        scenario_id
        and not Scenarios.objects.filter(
            explicit_workspace_filter(workspace),
            pk=scenario_id,
            organization=organization,
            deleted=False,
        ).exists()
    ):
        raise Http404("Scenario not found")


def validate_prompt_references(entries, organization, workspace):
    for entry in entries:
        http = entry.get("http") or {}
        if http.get("protocol") == "voice":
            voice_references_for(
                organization,
                workspace,
                http.get("agent_definition_id"),
                http.get("scenario_id"),
            )
            continue
        if entry.get("agent_version") or entry.get("agent_id"):
            agent_version_for(
                organization,
                workspace,
                entry.get("agent_id"),
                entry.get("agent_version"),
            )
        elif entry.get("prompt_version") or entry.get("prompt_id"):
            prompt_version_for(
                organization,
                workspace,
                entry.get("prompt_id"),
                entry.get("prompt_version"),
            )
