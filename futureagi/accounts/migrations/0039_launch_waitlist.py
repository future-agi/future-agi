import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0038_orgapikey_rl_trainer"),
    ]

    operations = [
        # db_default keeps the DB default so pods still on the old code can insert.
        migrations.AddField(
            model_name="organization",
            name="waitlist_gated",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AlterField(
            model_name="auditlog",
            name="action",
            field=models.CharField(
                choices=[
                    ("member.invited", "Member Invited"),
                    ("member.removed", "Member Removed"),
                    ("member.role_updated", "Member Role Updated"),
                    ("member.reactivated", "Member Reactivated"),
                    ("member.deactivated", "Member Deactivated"),
                    ("invite.resent", "Invite Resent"),
                    ("invite.cancelled", "Invite Cancelled"),
                    ("workspace_member.added", "Workspace Member Added"),
                    ("workspace_member.removed", "Workspace Member Removed"),
                    ("workspace_member.role_updated", "Workspace Member Role Updated"),
                    ("waitlist.granted", "Waitlist Granted"),
                    ("waitlist.rejected", "Waitlist Rejected"),
                ],
                max_length=64,
            ),
        ),
        migrations.CreateModel(
            name="WaitlistEntry",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("waitlisted", "Waitlisted"),
                            ("priority_review", "Priority Review"),
                            ("granted", "Granted"),
                        ],
                        default="waitlisted",
                        max_length=32,
                    ),
                ),
                ("status_version", models.PositiveIntegerField(default=0)),
                ("work_email", models.BooleanField(default=False)),
                (
                    "building",
                    models.CharField(blank=True, default="", max_length=200),
                ),
                (
                    "stage",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("exploring", "Exploring"),
                            ("prototype", "Prototype"),
                            ("production", "Production"),
                        ],
                        default="",
                        max_length=16,
                    ),
                ),
                (
                    "needed_by",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("this_week", "This Week"),
                            ("this_month", "This Month"),
                            ("exploring", "Exploring"),
                        ],
                        default="",
                        max_length=16,
                    ),
                ),
                ("profiled_at", models.DateTimeField(blank=True, null=True)),
                ("fit_score", models.SmallIntegerField(default=0)),
                (
                    "post_url",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                (
                    "post_status_id",
                    models.CharField(blank=True, max_length=20, null=True),
                ),
                ("post_submitted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "rejection_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("post_unavailable", "Post deleted or not public"),
                            ("off_topic", "Not about what you're building"),
                            ("other", "Other"),
                        ],
                        default="",
                        max_length=32,
                    ),
                ),
                ("rejected_at", models.DateTimeField(blank=True, null=True)),
                ("granted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "granted_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("admin", "Admin"),
                            ("waitlist_disabled", "Waitlist Disabled"),
                        ],
                        default="",
                        max_length=32,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "granted_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="waitlist_entry",
                        to="accounts.organization",
                    ),
                ),
                (
                    "rejected_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="waitlist_entry",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "waitlist entries",
                "permissions": [
                    (
                        "manage_waitlist",
                        "Can grant access and reject posts on the launch waitlist",
                    )
                ],
                "indexes": [
                    models.Index(
                        fields=["status", "-fit_score", "created_at"],
                        name="waitlist_queue_order",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("post_status_id__isnull", False)),
                        fields=("post_status_id",),
                        name="unique_waitlist_post_status_id",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="WaitlistSettings",
            fields=[
                (
                    "id",
                    models.PositiveSmallIntegerField(
                        default=1, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("enabled", models.BooleanField(default=True)),
                ("book_call_url", models.URLField(blank=True, default="")),
                ("allowed_domains", models.JSONField(blank=True, default=list)),
                ("env_seen_on", models.BooleanField(default=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "updated_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "waitlist settings",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("id", 1)),
                        name="waitlist_settings_single_row",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="WaitlistNotification",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("on_list", "On List"),
                            ("post_received", "Post Received"),
                            ("spot_ready", "Spot Ready"),
                            ("post_not_found", "Post Not Found"),
                            ("slack_priority", "Slack Priority"),
                        ],
                        max_length=32,
                    ),
                ),
                ("version", models.PositiveIntegerField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("sent_at", models.DateTimeField(blank=True, null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                (
                    "entry",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="notifications",
                        to="accounts.waitlistentry",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        condition=models.Q(("sent_at__isnull", True)),
                        fields=["created_at"],
                        name="waitlist_notification_pending",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("entry", "kind", "version"),
                        name="unique_waitlist_notification",
                    )
                ],
            },
        ),
    ]
