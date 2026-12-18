"""Shared round-three administration routes precede legacy resource routes."""

from django.urls import path

from model_hub.views.skills_hub_r3 import (
    ArchivedSkillRestoreReviewView,
    ArchivedSkillRestoreView,
    ArchivedSkillsView,
    DraftCheckpointRestoreView,
    DraftCheckpointsView,
    DraftCheckpointView,
    SpendPolicyView,
)
from model_hub.views.skills_migration import (
    LangfusePreviewView,
    MigrationExportView,
    MigrationReviewView,
)
from model_hub.views.skills_upload_plans import (
    UploadPlanPreviewView,
    UploadPlanPublishView,
    UploadPlanReviseView,
)
from model_hub.views.skills_workflows import (
    EvidenceAnnotationsView,
    EvidenceReferenceView,
    IntakeAcceptView,
    IntakePlanView,
    IntakePreviewView,
    IntakeReceiptsView,
    IntakeReconcileView,
    TraceCaptureAcceptView,
    TraceCapturePreviewView,
    TraceCaptureSourceView,
)

# J1 retained migration: no source writes or release-label movement.
urlpatterns = [
    path("archived/", ArchivedSkillsView.as_view(), name="skills-archived"),
    path(
        "archived/<uuid:resource_id>/restore-review/",
        ArchivedSkillRestoreReviewView.as_view(),
        name="skills-archived-restore-review",
    ),
    path(
        "archived/<uuid:resource_id>/restore/",
        ArchivedSkillRestoreView.as_view(),
        name="skills-archived-restore",
    ),
    path(
        "intake/langfuse/preview/",
        LangfusePreviewView.as_view(),
        name="skills-langfuse-preview",
    ),
    path(
        "intake/<uuid:plan_id>/review/",
        MigrationReviewView.as_view(),
        name="skills-migration-review",
    ),
    path(
        "<uuid:resource_id>/versions/<int:number>/migration-export/",
        MigrationExportView.as_view(),
        name="skills-migration-export",
    ),
    path("intake/preview/", IntakePreviewView.as_view(), name="skills-intake-preview"),
    path("intake/<uuid:plan_id>/", IntakePlanView.as_view(), name="skills-intake-plan"),
    path(
        "intake/<uuid:plan_id>/accept/",
        IntakeAcceptView.as_view(),
        name="skills-intake-accept",
    ),
    path(
        "intake/<uuid:plan_id>/reconcile/",
        IntakeReconcileView.as_view(),
        name="skills-intake-reconcile",
    ),
    path(
        "intake/<uuid:plan_id>/receipts/",
        IntakeReceiptsView.as_view(),
        name="skills-intake-receipts",
    ),
    path(
        "import/plans/",
        UploadPlanPreviewView.as_view(),
        name="skills-upload-plan-preview",
    ),
    path(
        "import/plans/<uuid:plan_id>/publish/",
        UploadPlanPublishView.as_view(),
        name="skills-upload-plan-publish",
    ),
    path(
        "import/plans/<uuid:plan_id>/revise/",
        UploadPlanReviseView.as_view(),
        name="skills-upload-plan-revise",
    ),
    path(
        "contexts/<uuid:context_id>/captures/source/",
        TraceCaptureSourceView.as_view(),
        name="context-capture-source",
    ),
    path(
        "contexts/<uuid:context_id>/captures/preview/",
        TraceCapturePreviewView.as_view(),
        name="context-capture-preview",
    ),
    path(
        "contexts/<uuid:context_id>/captures/<uuid:capture_id>/accept/",
        TraceCaptureAcceptView.as_view(),
        name="context-capture-accept",
    ),
    path(
        "evidence/<str:source>/<uuid:source_id>/",
        EvidenceReferenceView.as_view(),
        name="skills-evidence-reference",
    ),
    path(
        "evidence/<str:source>/<uuid:source_id>/annotations/",
        EvidenceAnnotationsView.as_view(),
        name="skills-evidence-annotations",
    ),
    path(
        "<uuid:resource_id>/draft/checkpoints/<uuid:checkpoint_id>/restore/",
        DraftCheckpointRestoreView.as_view(),
        name="skill-checkpoint-restore",
    ),
    path(
        "contexts/<uuid:resource_id>/draft/checkpoints/<uuid:checkpoint_id>/restore/",
        DraftCheckpointRestoreView.as_view(resource_kind="agent_context"),
        name="context-checkpoint-restore",
    ),
    path(
        "<uuid:resource_id>/draft/checkpoints/<uuid:checkpoint_id>/",
        DraftCheckpointView.as_view(),
        name="skill-checkpoint",
    ),
    path(
        "contexts/<uuid:resource_id>/draft/checkpoints/<uuid:checkpoint_id>/",
        DraftCheckpointView.as_view(resource_kind="agent_context"),
        name="context-checkpoint",
    ),
    path("spend-policy/", SpendPolicyView.as_view(), name="skills-spend-policy"),
    path(
        "<uuid:resource_id>/draft/checkpoints/",
        DraftCheckpointsView.as_view(),
        name="skill-checkpoints",
    ),
    path(
        "contexts/<uuid:resource_id>/draft/checkpoints/",
        DraftCheckpointsView.as_view(resource_kind="agent_context"),
        name="context-checkpoints",
    ),
]
