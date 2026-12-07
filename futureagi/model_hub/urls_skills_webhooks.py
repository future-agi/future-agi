"""Literal webhook settings routes, before legacy UUID skill routes."""

from django.urls import path

from model_hub.views.skills_webhooks import (
    SkillWebhookDeliveriesView,
    SkillWebhooksView,
    SkillWebhookView,
)

urlpatterns = [
    path("webhooks/", SkillWebhooksView.as_view(), name="skills-webhooks"),
    path(
        "webhooks/<uuid:endpoint_id>/",
        SkillWebhookView.as_view(),
        name="skills-webhook",
    ),
    path(
        "webhooks/<uuid:endpoint_id>/deliveries/",
        SkillWebhookDeliveriesView.as_view(),
        name="skills-webhook-deliveries",
    ),
]
