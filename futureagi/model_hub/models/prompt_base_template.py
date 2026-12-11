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
                                "Review the following {{language}} diff:\n\n{{code_diff}}"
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
                                "Extract only facts explicitly stated in the source text and "
                                "return a valid JSON object matching the requested fields. "
                                "Use null for missing values."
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
                                "Fields: {{fields}}\n\nSource text:\n{{source_text}}"
                            ),
                        }
                    ],
                },
            ],
            "configuration": {
                "model_detail": {"type": "llm"},
                "output_format": "json",
                "temperature": 0.0,
            },
        },
    },
    {
        "name": "Customer Support Triage",
        "category": "Support",
        "prompt_config_snapshot": {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "You are a calm, empathetic support specialist. Classify the "
                                "customer's issue, note urgency, and draft a helpful reply."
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
                                "Product context:\n{{product_context}}"
                            ),
                        }
                    ],
                },
            ],
            "configuration": {
                "model_detail": {"type": "llm"},
                "output_format": "string",
                "temperature": 0.4,
            },
        },
    },
    {
        "name": "Executive Summary",
        "category": "Summarization",
        "prompt_config_snapshot": {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Summarize long documents into key takeaways, open risks, "
                                "and concrete next steps in under 200 words."
                            ),
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Summarize the following document:\n\n{{document}}",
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
        "name": "SQL Query Builder",
        "category": "Data",
        "prompt_config_snapshot": {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Write clean, read-only SQL queries that answer the user's "
                                "question using only the tables and columns in the provided "
                                "schema."
                            ),
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Schema:\n{{schema}}\n\nQuestion:\n{{question}}",
                        }
                    ],
                },
            ],
            "configuration": {
                "model_detail": {"type": "llm"},
                "output_format": "string",
                "temperature": 0.0,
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
        """Idempotently seed starter global sample templates for the template library."""
        created = []
        for spec in DEFAULT_SAMPLE_PROMPT_TEMPLATES:
            existing = cls.no_workspace_objects.filter(
                name=spec["name"],
                is_sample=True,
                organization__isnull=True,
                workspace__isnull=True,
                deleted=False,
            ).first()
            if existing is None:
                created.append(
                    cls.no_workspace_objects.create(
                        name=spec["name"],
                        category=spec["category"],
                        is_sample=True,
                        organization=None,
                        workspace=None,
                        prompt_config_snapshot=copy.deepcopy(
                            spec["prompt_config_snapshot"]
                        ),
                    )
                )
        return created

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
