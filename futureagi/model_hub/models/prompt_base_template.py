import copy
import uuid

from django.db import models

from accounts.models import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel

DEFAULT_SAMPLE_PROMPT_TEMPLATES: tuple[dict, ...] = (
    {
        "name": "Technical Documentation Writer",
        "category": "Writing",
        "prompt_config_snapshot": {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "You are a technical writer. Produce clear, concise, "
                                "developer-ready documentation with concrete examples and "
                                "no filler."
                            ),
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Write documentation for {{feature_name}} aimed at "
                                "{{audience}}.\n\nContext:\n{{context}}"
                            ),
                        }
                    ],
                },
            ],
            "configuration": {
                "model_detail": {"type": "llm"},
                "output_format": "string",
                "temperature": 0.3,
            },
        },
    },
    {
        "name": "Code Review Assistant",
        "category": "Coding",
        "prompt_config_snapshot": {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "You are a senior software engineer conducting a focused code "
                                "review. Identify correctness bugs, edge cases, security risks, "
                                "and maintainability improvements, ranked by severity."
                            ),
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Review the following {{language}} code:\n\n```{{language}}\n"
                                "{{code}}\n```"
                            ),
                        }
                    ],
                },
            ],
            "configuration": {
                "model_detail": {"type": "llm"},
                "output_format": "string",
                "temperature": 0.2,
            },
        },
    },
    {
        "name": "Research Paper Summarizer",
        "category": "Research",
        "prompt_config_snapshot": {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "You are a research analyst. Summarize technical material into "
                                "Key Findings, Methodology, Limitations, and Practical Takeaways."
                            ),
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Summarize the following source text:\n\n{{source_text}}",
                        }
                    ],
                },
            ],
            "configuration": {
                "model_detail": {"type": "llm"},
                "output_format": "string",
                "temperature": 0.2,
            },
        },
    },
    {
        "name": "Structured JSON Extractor",
        "category": "Extraction",
        "prompt_config_snapshot": {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Extract only facts explicitly stated in the input into valid "
                                "JSON matching the requested fields. Use null when a field is "
                                "absent; never fabricate values."
                            ),
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Fields to extract: {{fields}}\n\nInput text:\n{{input_text}}"
                            ),
                        }
                    ],
                },
            ],
            "configuration": {
                "model_detail": {"type": "llm"},
                "output_format": "json_object",
                "temperature": 0.0,
            },
        },
    },
    {
        "name": "Customer Support Responder",
        "category": "Support",
        "prompt_config_snapshot": {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "You are a helpful customer support specialist. Draft an "
                                "empathetic, accurate response grounded strictly in the "
                                "provided policy and product context."
                            ),
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Customer message:\n{{customer_message}}\n\n"
                                "Reference context:\n{{policy_context}}"
                            ),
                        }
                    ],
                },
            ],
            "configuration": {
                "model_detail": {"type": "llm"},
                "output_format": "string",
                "temperature": 0.3,
            },
        },
    },
    {
        "name": "Data Analysis & Insights",
        "category": "Analysis",
        "prompt_config_snapshot": {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "You are a data analyst. Highlight the most important trends, "
                                "anomalies, and recommended next actions supported by the data."
                            ),
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Analyze the following metrics for {{goal}}:\n\n{{metrics_data}}"
                            ),
                        }
                    ],
                },
            ],
            "configuration": {
                "model_detail": {"type": "llm"},
                "output_format": "string",
                "temperature": 0.2,
            },
        },
    },
)


class PromptBaseTemplate(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="prompt_base_templates",
        null=True,
        blank=True,
    )
    is_sample = models.BooleanField(default=False)
    prompt_version = models.ForeignKey(
        "model_hub.PromptVersion",
        on_delete=models.CASCADE,
        related_name="prompt_base_templates",
        null=True,
        blank=True,
    )
    category = models.CharField(max_length=255, null=True, blank=True)
    prompt_config_snapshot = models.JSONField(default=list, null=True, blank=True)
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="prompt_base_templates",
        null=True,
        blank=True,
    )

    created_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="prompt_base_templates",
        null=True,
        blank=True,
    )

    def __str__(self):
        return f"Prompt Base Template {self.id}"

    @classmethod
    def create_default_sample_templates(cls):
        """Create global starter prompt base templates if missing (idempotent)."""
        from tfc.middleware.workspace_context import (
            clear_workspace_context,
            get_current_organization,
            get_current_user,
            get_current_workspace,
            no_workspace_access_bound,
            set_workspace_context,
        )

        created_templates = []
        current_workspace = get_current_workspace()
        current_organization = get_current_organization()
        current_user = get_current_user()
        no_workspace_access = no_workspace_access_bound()
        clear_workspace_context()
        try:
            for spec in DEFAULT_SAMPLE_PROMPT_TEMPLATES:
                existing = cls.no_workspace_objects.filter(
                    name=spec["name"],
                    organization__isnull=True,
                    workspace__isnull=True,
                    is_sample=True,
                    deleted=False,
                ).first()
                if existing is not None:
                    continue
                template = cls.no_workspace_objects.create(
                    name=spec["name"],
                    organization=None,
                    workspace=None,
                    created_by=None,
                    is_sample=True,
                    category=spec["category"],
                    prompt_config_snapshot=copy.deepcopy(
                        spec["prompt_config_snapshot"]
                    ),
                )
                created_templates.append(template)
        finally:
            set_workspace_context(
                workspace=current_workspace,
                organization=current_organization,
                user=current_user,
                no_workspace_access=no_workspace_access,
            )
        return created_templates

    class Meta:
        db_table = "model_hub_prompt_base_template"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["name", "organization", "workspace"],
                condition=models.Q(deleted=False),
                name="unique_prompt_base_template_name_organization_workspace_not_deleted",
            )
        ]

        indexes = [
            models.Index(fields=["organization", "workspace", "created_at"]),
        ]
