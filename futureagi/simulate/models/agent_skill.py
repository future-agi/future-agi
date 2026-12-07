"""Library skill bindings attached to specific agent versions."""

import uuid

from django.db import models


class AgentVersionSkill(models.Model):
    """Links an agent version to a workspace Skills library skill by label or pinned version."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent_version = models.ForeignKey(
        "simulate.AgentVersion",
        on_delete=models.CASCADE,
        related_name="library_skill_bindings",
    )
    skill = models.ForeignKey(
        "model_hub.HubSkill",
        on_delete=models.PROTECT,
        related_name="agent_version_bindings",
    )
    selector = models.JSONField(
        default=dict,
        help_text='Either {"label": "<label_name>"} or {"version_id": "<uuid>"}.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "simulate_agent_version_skill"
        constraints = [
            models.UniqueConstraint(
                fields=["agent_version", "skill"],
                name="uniq_simulate_agent_version_skill",
            ),
        ]
        indexes = [
            models.Index(
                fields=["skill", "agent_version"],
                name="sim_agent_ver_skill_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"AgentVersionSkill({self.agent_version_id}, {self.skill_id})"
