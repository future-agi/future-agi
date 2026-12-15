import uuid

from django.conf import settings as django_settings
from django.db import models

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace


class GitHubInstallRequest(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    github_user_id = models.BigIntegerField(unique=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="github_install_requests",
    )
    requested_by = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="github_install_requests",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    requested_at = models.DateTimeField()

    class Meta:
        db_table = "integrations_github_install_request"

    def __str__(self) -> str:
        return f"GitHubInstallRequest {self.github_user_id} for {self.organization_id}"
