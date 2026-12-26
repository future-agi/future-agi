"""Validation and normalization tests for Insights report attribute keys."""

import pytest
from rest_framework import status

from tracer.models.insights import InsightConfig
from tracer.tests.test_insights_api import (
    CONFIGS,
    RUNS,
    insight_enabled,  # noqa: F401
    new_run_body,
)
from tracer.views.run_insights import RunInsightConfigSerializer


@pytest.mark.django_db
def test_patch_rejects_overlong_and_trailing_underscore_attribute_keys(
    auth_client,
    observe_project,
):
    created = auth_client.post(
        RUNS, new_run_body(observe_project), format="json"
    ).json()["result"]
    config_id = created["config_id"]
    initial = InsightConfig.objects.get(id=config_id).attributes

    long_pair = [
        {
            "key": "customer_mentioned_competitor_pricing_in_message",
            "type": "boolean",
            "description": "",
            "filter_by": False,
        },
        {
            "key": "customer_mentioned_competitor_pricing_in_reply",
            "type": "boolean",
            "description": "",
            "filter_by": False,
        },
    ]
    res = auth_client.patch(
        f"{CONFIGS}{config_id}/", {"attributes": long_pair}, format="json"
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert InsightConfig.objects.get(id=config_id).attributes == initial

    trailing = auth_client.patch(
        f"{CONFIGS}{config_id}/",
        {"attributes": [{"key": "refund_", "type": "boolean"}]},
        format="json",
    )
    assert trailing.status_code == status.HTTP_400_BAD_REQUEST
    assert InsightConfig.objects.get(id=config_id).attributes == initial

    duplicate = auth_client.patch(
        f"{CONFIGS}{config_id}/",
        {
            "attributes": [
                {"key": "refund", "type": "boolean"},
                {"key": "refund", "type": "boolean"},
            ]
        },
        format="json",
    )
    assert duplicate.status_code == status.HTTP_400_BAD_REQUEST

    exact_40 = "a" * 40
    ok = auth_client.patch(
        f"{CONFIGS}{config_id}/",
        {"attributes": [{"key": exact_40, "type": "boolean"}]},
        format="json",
    )
    assert ok.status_code == status.HTTP_200_OK
    assert ok.json()["result"]["attributes"][0]["key"] == exact_40


@pytest.mark.django_db
def test_create_run_rejects_41_char_key_and_normalizes_attribute_fields(
    auth_client,
    observe_project,
):
    bad_body = new_run_body(observe_project)
    bad_body["config"]["attributes"] = [{"key": "a" * 41, "type": "boolean"}]
    bad = auth_client.post(RUNS, bad_body, format="json")
    assert bad.status_code == status.HTTP_400_BAD_REQUEST
    assert not InsightConfig.objects.exists()

    good_body = new_run_body(observe_project)
    good_body["config"]["attributes"] = [
        {
            "key": "order_total",
            "type": "number",
            "filter_by": True,
            "description": "  total  ",
        }
    ]
    good = auth_client.post(RUNS, good_body, format="json")
    assert good.status_code == status.HTTP_200_OK
    config = InsightConfig.objects.get(id=good.json()["result"]["config_id"])
    assert config.attributes == [
        {
            "key": "order_total",
            "type": "number",
            "filter_by": False,
            "description": "total",
        }
    ]


def test_run_insight_config_serializer_enforces_attribute_key_rules():
    base = {
        "name": "Report",
        "lens": "failures",
        "question": "What failed?",
    }
    bad_long = RunInsightConfigSerializer(
        data={**base, "attributes": [{"key": "a" * 41, "type": "boolean"}]}
    )
    assert not bad_long.is_valid()

    bad_trailing = RunInsightConfigSerializer(
        data={**base, "attributes": [{"key": "refund_", "type": "boolean"}]}
    )
    assert not bad_trailing.is_valid()

    bad_dup = RunInsightConfigSerializer(
        data={
            **base,
            "attributes": [
                {"key": "dup_key", "type": "boolean"},
                {"key": "dup_key", "type": "string"},
            ],
        }
    )
    assert not bad_dup.is_valid()

    good = RunInsightConfigSerializer(
        data={
            **base,
            "attributes": [
                {
                    "key": "order_total",
                    "type": "number",
                    "filter_by": True,
                    "description": "  padded  ",
                }
            ],
        }
    )
    assert good.is_valid(), good.errors
    assert good.validated_data["attributes"] == [
        {
            "key": "order_total",
            "type": "number",
            "filter_by": False,
            "description": "padded",
        }
    ]
