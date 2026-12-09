"""Comment threads with @mentions on observe traces, spans and sessions.

Distinct from ``SpanNotes`` (free-text span notes), which keep rendering
unchanged. A comment is addressed by ``(project, target_type, target_id)``:
span and trace ids are not unique across projects, so the project is part of
the address.
"""

import uuid

from django.db import models

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel
from tracer.models.project import Project

OBSERVE_COMMENT_BODY_MAX_LENGTH = 10000


class ObserveCommentTargetType(models.TextChoices):
    SPAN = "span", "Span"
    TRACE = "trace", "Trace"
    SESSION = "session", "Session"


class ObserveComment(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="observe_comments",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="observe_comments",
        null=True,
        blank=True,
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="observe_comments",
    )
    target_type = models.CharField(
        max_length=16, choices=ObserveCommentTargetType.choices
    )
    target_id = models.CharField(max_length=255)
    author = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="observe_comments_authored",
    )
    body = models.TextField()
    mentioned_users = models.ManyToManyField(
        User,
        blank=True,
        related_name="observe_comment_mentions",
    )

    class Meta:
        db_table = "tracer_observe_comment"
        ordering = ["created_at"]
        indexes = [
            models.Index(
                fields=["project", "target_type", "target_id"],
                name="observe_comment_target_idx",
            ),
        ]

    def __str__(self):
        return f"ObserveComment {self.id} on {self.target_type} {self.target_id}"
