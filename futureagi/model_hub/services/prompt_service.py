"""Service layer for prompt operations — shared by views and ai_tools."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from django.db import transaction
from django.db.models import Case, F, IntegerField, Max, When
from django.db.models.functions import Cast, Substr
from django.utils import timezone

from model_hub.utils.prompt_config import (
    TEMPLATE_FORMAT_JINJA2,
    canonical_template_format,
    resolve_prompt_template_format,
)
from tfc.utils.base_model import workspace_scope_q

logger = structlog.get_logger(__name__)


@dataclass
class ServiceError:
    message: str
    code: str = "ERROR"


def _version_number():
    """The number of a version named "v" plus a number; NULL for any other name.

    At most nine digits, so that the number always fits an integer.
    """
    return Case(
        When(
            template_version__regex=r"^v[0-9]{1,9}$",
            then=Cast(Substr("template_version", 2), IntegerField()),
        ),
        default=None,
        output_field=IntegerField(),
    )


def order_by_version_number(versions, *first):
    """Highest number first, then the versions with other names, newest first.

    ``first`` are orderings that come before the number.
    """
    return versions.annotate(version_number=_version_number()).order_by(
        *first, F("version_number").desc(nulls_last=True), "-created_at"
    )


def get_next_version_number(template_id, organization_id):
    """One more than the prompt's highest version number.

    Versions with other names do not count. Two callers can get the same
    number: the unique (prompt, version name) refuses the second insert.
    """
    from model_hub.models.run_prompt import PromptVersion

    highest = PromptVersion.objects.filter(
        original_template_id=template_id,
        original_template__organization_id=organization_id,
        deleted=False,
    ).aggregate(highest=Max(_version_number()))["highest"]
    return (highest or 0) + 1


def _normalize_message_content(messages):
    """Normalize message content from plain strings to list-of-objects format.

    Converts {"role": "user", "content": "hello"} to
    {"role": "user", "content": [{"text": "hello", "type": "text"}]}.
    """
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            msg["content"] = [{"text": content, "type": "text"}]
    return messages


def _ensure_model_detail(config):
    """Ensure modelDetail is present in configuration.

    When prompts are created via MCP, the frontend's modelDetail is not set.
    This generates it from the model name so the prompt_config_snapshot
    matches the format expected by the frontend and API serializers.
    """
    if not isinstance(config, dict) or "configuration" not in config:
        return
    configuration = config["configuration"]
    if "model" not in configuration or "modelDetail" in configuration:
        return

    model_name = configuration["model"]
    if not model_name:
        return

    try:
        from agentic_eval.core_evals.run_prompt.litellm_models import (
            LiteLLMModelManager,
        )
        from model_hub.models.choices import ProviderLogoUrls
        from model_hub.utils.utils import get_model_mode

        model_manager = LiteLLMModelManager(model_name=model_name, organization_id=None)
        provider = model_manager.get_provider(model_name=model_name)
        configuration["model_detail"] = {
            "logo_url": ProviderLogoUrls.get_url_by_provider(provider),
            "providers": provider,
            "model_name": model_name,
            "is_available": True,
            "type": get_model_mode(model_name),
        }
    except Exception as e:
        logger.warning(f"Could not generate model_detail for {model_name}: {e}")
        configuration["model_detail"] = {
            "logo_url": None,
            "providers": "unknown",
            "model_name": model_name,
            "is_available": False,
            "type": "chat",
        }


def _normalize_prompt_config(prompt_config):
    """Normalize all messages in a prompt config list to use structured content."""
    if not prompt_config or not isinstance(prompt_config, list):
        return prompt_config
    for cfg in prompt_config:
        messages = cfg.get("messages", [])
        _normalize_message_content(messages)
        _ensure_model_detail(cfg)
    return prompt_config


def _extract_variables(prompt_config):
    """Extract {{variable}} names from prompt config messages.

    When template_format is "jinja", delegates to the Jinja2 AST-based extractor
    so that loop-scoped / set-scoped variables are correctly excluded.
    """
    variables = set()
    if not prompt_config or not isinstance(prompt_config, list):
        return list(variables)

    # Determine template_format from the first config entry, preferring the
    # current run_prompt_config key over the legacy configuration key.
    template_format = None
    if prompt_config:
        template_format = resolve_prompt_template_format(prompt_config[0])

    use_jinja = canonical_template_format(template_format) == TEMPLATE_FORMAT_JINJA2

    for cfg in prompt_config:
        messages = cfg.get("messages", [])
        for msg in messages:
            content = msg.get("content", "")
            texts = []
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        texts.append(part.get("text", ""))
            elif isinstance(content, str):
                texts.append(content)

            if use_jinja:
                from model_hub.utils.jinja_variables import extract_jinja_variables
            for text in texts:
                if use_jinja:
                    variables.update(extract_jinja_variables(text))
                else:
                    variables.update(re.findall(r"\{\{(\w+)\}\}", text))
    return sorted(variables)


def create_prompt_template(
    *,
    name,
    organization,
    workspace,
    user,
    prompt_config=None,
    description="",
    folder_id=None,
    model=None,
    variable_values=None,
    is_draft=True,
    commit_message="",
):
    """Create a prompt template with an initial version.

    Returns:
        dict with template, version, template_id, version_id, version_number, variable_names, prompt_config
        or ServiceError
    """
    from model_hub.models.run_prompt import PromptTemplate, PromptVersion

    # Check duplicate name within the target workspace scope (including NULL rows
    # when targeting the default workspace).
    if workspace is not None:
        duplicate_exists = PromptTemplate.no_workspace_objects.filter(
            workspace_scope_q(PromptTemplate, workspace),
            name=name,
            organization=organization,
            deleted=False,
        ).exists()
    else:
        duplicate_exists = PromptTemplate.objects.filter(
            name=name,
            organization=organization,
            deleted=False,
        ).exists()
    if duplicate_exists:
        return ServiceError(
            f"A prompt template named '{name}' already exists.", "DUPLICATE_NAME"
        )

    # Build default prompt config if not provided
    if not prompt_config:
        default_model = model or "gpt-4o"
        prompt_config = [
            {
                "messages": [
                    {
                        "role": "system",
                        "content": [
                            {"text": "You are a helpful assistant.", "type": "text"}
                        ],
                    },
                    {
                        "role": "user",
                        "content": [{"text": "{{input}}", "type": "text"}],
                    },
                ],
                "placeholders": [],
                "configuration": {
                    "model": default_model,
                    "temperature": 0.7,
                    "max_tokens": 1000,
                    "top_p": 1,
                    "presence_penalty": 0,
                    "frequency_penalty": 0,
                    "response_format": "text",
                },
            }
        ]

    # Normalize message content to list-of-objects format
    _normalize_prompt_config(prompt_config)

    variable_names = _extract_variables(prompt_config)

    # Build variable_values: merge extracted variable names with provided values
    resolved_variable_values = {}
    for v in variable_names:
        if variable_values and v in variable_values:
            resolved_variable_values[v] = variable_values[v]
        else:
            resolved_variable_values[v] = []

    # Create template
    create_kwargs = {
        "name": name,
        "description": description,
        "organization": organization,
        "workspace": workspace,
        "created_by": user,
        "variable_names": resolved_variable_values,
        "placeholders": {},
    }

    if folder_id:
        try:
            from model_hub.models.run_prompt import PromptFolder

            folder = PromptFolder.objects.get(
                id=folder_id, organization=organization, deleted=False
            )
            create_kwargs["prompt_folder"] = folder
        except Exception:
            pass  # Folder not found, skip

    template = PromptTemplate.objects.create(**create_kwargs)
    template.collaborators.add(user)

    # Create initial version (v1, default)
    version = PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot=prompt_config[0],
        is_default=True,
        is_draft=is_draft,
        commit_message=commit_message or "",
        variable_names=resolved_variable_values,
        placeholders={},
    )

    return {
        "template": template,
        "version": version,
        "template_id": str(template.id),
        "version_id": str(version.id),
        "version_number": "v1",
        "variable_names": variable_names,
        "variable_values": resolved_variable_values,
        "prompt_config": prompt_config,
    }


def create_prompt_version(
    *,
    template_id,
    organization,
    prompt_config,
    commit_message=None,
    set_default=False,
    metadata=None,
    variable_values=None,
    workspace=None,
):
    """Create a new version of a prompt template.

    Returns:
        dict with template, version, template_id, version_id, version_number,
        is_default, is_draft, variable_names or ServiceError
    """
    from model_hub.models.run_prompt import PromptTemplate, PromptVersion

    try:
        if workspace is not None:
            template = PromptTemplate.no_workspace_objects.get(
                workspace_scope_q(PromptTemplate, workspace),
                id=template_id,
                organization=organization,
                deleted=False,
            )
        else:
            template = PromptTemplate.objects.get(
                id=template_id,
                organization=organization,
                deleted=False,
            )
    except PromptTemplate.DoesNotExist:
        return ServiceError(f"Prompt template {template_id} not found.", "NOT_FOUND")

    next_num = get_next_version_number(template.id, organization.id)
    version_str = f"v{next_num}"

    # Normalize message content to list-of-objects format
    _normalize_prompt_config(prompt_config)

    variable_names = _extract_variables(prompt_config)

    # New templates store variable inputs under variable_names. Legacy service
    # rows used a name list and kept their variable defaults in placeholders.
    parent_values = template.variable_names
    if isinstance(parent_values, list):
        parent_values = template.placeholders
    if not isinstance(parent_values, dict):
        parent_values = {}
    resolved_variable_values = {
        name: (variable_values or {}).get(name, parent_values.get(name, []))
        for name in variable_names
    }

    create_version_kwargs = {
        "original_template": template,
        "template_version": version_str,
        "prompt_config_snapshot": prompt_config[0],
        "is_default": set_default,
        "is_draft": not bool(commit_message),
        "commit_message": commit_message or "",
        "variable_names": resolved_variable_values,
        "placeholders": {},
    }
    if metadata is not None:
        create_version_kwargs["metadata"] = metadata

    version = PromptVersion.objects.create(**create_version_kwargs)

    return {
        "template": template,
        "version": version,
        "template_id": str(template.id),
        "version_id": str(version.id),
        "version_number": version_str,
        "is_default": version.is_default,
        "is_draft": version.is_draft,
        "variable_names": variable_names,
    }


def agents_using_prompt(template: Any, workspace: Any = None) -> list[dict[str, str]]:
    """The Playground agents with a step that uses this prompt, by name.

    Like the agent list, only agents of the prompt's organization and of the
    given workspace (else the prompt's own) are named.
    """
    from agent_playground.models.prompt_template_node import PromptTemplateNode

    workspace_id = getattr(workspace, "pk", None) or template.workspace_id
    agents = (
        PromptTemplateNode.no_workspace_objects.filter(
            prompt_template=template,
            node__deleted=False,
            node__graph_version__deleted=False,
            node__graph_version__graph__deleted=False,
            node__graph_version__graph__is_template=False,
            node__graph_version__graph__organization_id=template.organization_id,
            node__graph_version__graph__workspace_id=workspace_id,
        )
        .order_by("node__graph_version__graph__name", "node__graph_version__graph_id")
        .values_list(
            "node__graph_version__graph_id", "node__graph_version__graph__name"
        )
        .distinct()
    )
    return [{"id": str(pk), "name": name} for pk, name in agents]


def delete_prompt_template(template: Any, now: datetime | None = None) -> datetime:
    """Soft-delete a prompt template and its live versions with one timestamp."""
    from model_hub.models.run_prompt import PromptVersion

    deleted_at: datetime = now or timezone.now()
    with transaction.atomic():
        template.deleted = True
        template.deleted_at = deleted_at
        template.save(update_fields=["deleted", "deleted_at", "updated_at"])
        PromptVersion.no_workspace_objects.filter(
            original_template=template,
            deleted=False,
        ).update(
            deleted=True,
            deleted_at=deleted_at,
        )
    return deleted_at


def set_default_prompt_version(*, template, version_id=None, version_name=None):
    """Set an existing live version as default without creating a new version."""
    from model_hub.models.run_prompt import PromptTemplate, PromptVersion

    lookup = {"original_template": template, "deleted": False}
    if version_id is not None:
        lookup["id"] = version_id
    elif version_name is not None:
        lookup["template_version"] = version_name
    else:
        raise ValueError("Either version_id or version_name is required.")

    with transaction.atomic():
        try:
            PromptTemplate.lock_for_default_selection(template.pk)
        except PromptTemplate.DoesNotExist:
            raise PromptVersion.DoesNotExist from None
        version_obj = PromptVersion.no_workspace_objects.select_for_update().get(
            **lookup
        )
        version_obj.is_default = True
        version_obj.save(update_fields=["is_default", "updated_at"])
    return version_obj
