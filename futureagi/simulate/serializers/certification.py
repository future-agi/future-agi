from __future__ import annotations

import datetime
import re

from rest_framework import serializers

_WEEK_PERIOD_RE = re.compile(r"^week-([0-9]{4})-W([0-9]{2})$")
_DAY_PERIOD_RE = re.compile(r"^day-([0-9]{4})-([0-9]{2})-([0-9]{2})$")


def validate_schedule_period(
    period: object, *, today_utc: datetime.date | None = None
) -> str:
    """Validate ``week-YYYY-Www`` or ``day-YYYY-MM-DD`` (ASCII digits, valid UTC date, <= +1d future)."""
    if not isinstance(period, str):
        raise serializers.ValidationError(
            "schedule_period must be week-YYYY-Www or day-YYYY-MM-DD"
        )
    now_date = today_utc or datetime.datetime.now(datetime.UTC).date()
    max_allowed = now_date + datetime.timedelta(days=1)

    week_match = _WEEK_PERIOD_RE.fullmatch(period)
    if week_match is not None:
        year, week = int(week_match.group(1)), int(week_match.group(2))
        try:
            monday = datetime.date.fromisocalendar(year, week, 1)
        except ValueError as exc:
            raise serializers.ValidationError(
                "schedule_period must be a valid ISO week (week-YYYY-Www)"
            ) from exc
        if monday > max_allowed:
            raise serializers.ValidationError(
                "schedule_period cannot be more than 1 day in the future (UTC)"
            )
        return period

    day_match = _DAY_PERIOD_RE.fullmatch(period)
    if day_match is not None:
        year, month, day = (
            int(day_match.group(1)),
            int(day_match.group(2)),
            int(day_match.group(3)),
        )
        try:
            parsed = datetime.date(year, month, day)
        except ValueError as exc:
            raise serializers.ValidationError(
                "schedule_period must be a valid calendar date (day-YYYY-MM-DD)"
            ) from exc
        if parsed > max_allowed:
            raise serializers.ValidationError(
                "schedule_period cannot be more than 1 day in the future (UTC)"
            )
        return period

    raise serializers.ValidationError(
        "schedule_period must be week-YYYY-Www or day-YYYY-MM-DD"
    )


class CertificationCampaignCreateSerializer(serializers.Serializer):
    """Admission request for a production certification campaign.

    The ``Idempotency-Key`` header identifies one admission request. Retrying
    with the same key (or requesting an active or ``completed`` release)
    returns the existing campaign; a new key after a failed or canceled
    attempt starts ``attempt + 1``.
    """

    deployment_id = serializers.CharField(max_length=128)
    deployment_identity = serializers.DictField(required=True)
    suite_key = serializers.CharField(
        max_length=64, required=False, default="production_agents_v2"
    )
    tier = serializers.ChoiceField(
        choices=("quick", "full"), required=False, default="full"
    )
    lanes = serializers.ListField(
        child=serializers.CharField(max_length=64),
        max_length=20,
        required=False,
        allow_empty=True,
    )
    case_keys = serializers.ListField(
        child=serializers.CharField(max_length=128),
        max_length=100,
        required=False,
        allow_empty=True,
    )

    def validate_deployment_identity(self, value):
        credential_keys = {
            "api_key",
            "apikey",
            "secret",
            "client_secret",
            "password",
            "token",
            "access_token",
            "refresh_token",
            "authorization",
        }

        def contains_credentials(item):
            if isinstance(item, dict):
                return any(
                    str(key).lower().replace("-", "_") in credential_keys
                    or contains_credentials(nested)
                    for key, nested in item.items()
                )
            if isinstance(item, list):
                return any(contains_credentials(nested) for nested in item)
            return isinstance(item, str) and bool(
                re.search(r"(?i)\bbearer\s+[a-z0-9._-]{10,}", item)
            )

        if contains_credentials(value):
            raise serializers.ValidationError(
                "deployment_identity must not contain credentials or tokens"
            )
        required_components = {
            "futureagi-application-backend",
            "futureagi-application-temporal-worker-simulation-runner",
        }
        namespace = value.get("namespace")
        helm = value.get("helm_release")
        snapshot = value.get("alk_snapshot")
        components = value.get("components")
        digest = value.get("release_digest")
        if not isinstance(namespace, str) or not namespace:
            raise serializers.ValidationError("namespace is required")
        if not isinstance(helm, dict) or not isinstance(helm.get("name"), str):
            raise serializers.ValidationError("Helm release name is required")
        if not isinstance(helm.get("revision"), int) or helm["revision"] < 1:
            raise serializers.ValidationError("Helm release revision must be positive")
        if not isinstance(snapshot, dict) or not all(
            isinstance(snapshot.get(key), str) and snapshot[key]
            for key in ("name", "digest")
        ):
            raise serializers.ValidationError(
                "ALK snapshot name and digest are required"
            )
        if not isinstance(components, list):
            raise serializers.ValidationError("components must be a list")
        by_name = {
            component.get("name"): component
            for component in components
            if isinstance(component, dict)
        }
        if set(by_name) != required_components:
            raise serializers.ValidationError(
                "components must contain exactly the backend and simulation runner"
            )
        if any(
            not isinstance(by_name[name].get("images"), dict)
            or not by_name[name]["images"]
            or any(
                not isinstance(image_id, str) or "@sha256:" not in image_id
                for image_id in by_name[name]["images"].values()
            )
            for name in required_components
        ):
            raise serializers.ValidationError(
                "component images must be nonempty maps of immutable sha256 references"
            )
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise serializers.ValidationError("release_digest must be lowercase sha256")
        from simulate.services.certification import compute_release_digest

        stable_identity = {
            "namespace": namespace,
            "helm_release": helm,
            "components": components,
        }
        actual = compute_release_digest(stable_identity)
        if actual != digest:
            raise serializers.ValidationError(
                "release_digest does not match the immutable release identity"
            )
        if "schedule_period" in value:
            validate_schedule_period(value["schedule_period"])
        return value

    def validate(self, attrs):
        from simulate.services.certification import build_deployment_id

        identity = attrs["deployment_identity"]
        expected = build_deployment_id(identity)
        if attrs["deployment_id"] != expected:
            raise serializers.ValidationError(
                {
                    "deployment_id": "does not match the release and ALK snapshot identity"
                }
            )
        return attrs


class CertificationCaseReadSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    case_key = serializers.CharField()
    sequence = serializers.IntegerField()
    state = serializers.CharField()
    quarantined = serializers.BooleanField()
    failure_class = serializers.CharField(allow_null=True)
    hosted_harness_job_id = serializers.UUIDField(allow_null=True)
    run_job_id = serializers.UUIDField(allow_null=True)
    reconciliation = serializers.DictField(allow_null=True)
    started_at = serializers.DateTimeField(allow_null=True)
    finished_at = serializers.DateTimeField(allow_null=True)


class CertificationCampaignReadSerializer(serializers.Serializer):
    """Secret-safe campaign projection — never exposes secret_refs or
    raw manifest material beyond what a reviewer needs."""

    id = serializers.UUIDField()
    state = serializers.CharField()
    suite_key = serializers.CharField()
    tier = serializers.CharField()
    attempt = serializers.IntegerField()
    suite_digest = serializers.CharField()
    deployment_id = serializers.CharField()
    deployment_identity = serializers.DictField()
    cases_total = serializers.IntegerField()
    cases_completed = serializers.IntegerField()
    cases_failed = serializers.IntegerField()
    result = serializers.DictField(allow_null=True)
    created_at = serializers.DateTimeField()
    started_at = serializers.DateTimeField(allow_null=True)
    finished_at = serializers.DateTimeField(allow_null=True)
    cancel_requested_at = serializers.DateTimeField(allow_null=True)
    cases = CertificationCaseReadSerializer(many=True)
