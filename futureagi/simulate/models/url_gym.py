"""Queryable persistence model for URL-to-Gym website-capture builds."""

from __future__ import annotations

from django.contrib.postgres.fields import ArrayField
from django.db import models

from simulate.constants.url_gym import UrlGymMode, UrlGymTrack


class HarnessUrlGymBuild(models.Model):
    """Tracks target metadata, resolved track, and provenance for a URL-to-Gym build."""

    job = models.OneToOneField(
        "simulate.HostedHarnessJob",
        on_delete=models.CASCADE,
        related_name="url_gym",
    )
    target_url = models.URLField(max_length=2048)
    target_host = models.CharField(max_length=255, db_index=True)
    requested_mode = models.CharField(
        max_length=16,
        choices=UrlGymMode.choices,
        default=UrlGymMode.AUTO,
    )
    resolved_track = models.CharField(
        max_length=16,
        choices=UrlGymTrack.choices,
        null=True,
        blank=True,
        db_index=True,
    )
    track_reasons = ArrayField(
        models.CharField(max_length=128),
        default=list,
        blank=True,
    )
    capture_epoch_ms = models.BigIntegerField(null=True, blank=True)
    miss_rate = models.FloatField(null=True, blank=True)
    structural_score = models.FloatField(null=True, blank=True)
    provenance = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "simulate_harness_url_gym_build"
        ordering = ("-created_at",)
        indexes = [
            models.Index(
                fields=["target_host", "resolved_track"],
                name="idx_url_gym_host_track",
            ),
        ]

    def __str__(self) -> str:
        track = self.resolved_track or self.requested_mode
        return f"HarnessUrlGymBuild(host={self.target_host}, track={track})"
