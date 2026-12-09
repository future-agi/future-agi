"""Run-setting help text says they are on by default and what turning them off does."""

import pytest

from model_hub.serializers.experiment_run_scope import (
    ExperimentLimitsSerializer,
    ExperimentSampleSerializer,
)
from model_hub.serializers.experiments import ExperimentCreateV2Serializer

REQUEST_REJECTION_HELP_TEXT = (
    "Experiment run settings are on by default. When a server turns them off, "
    "a create request that sends this field is refused (HTTP 400)."
)
METADATA_HELP_TEXT = (
    "Experiment run settings are on by default. When a server turns them off, "
    "only {} is accepted for this field, as a no-op; any other value is "
    "refused (HTTP 400)."
)
ERROR_POLICY_HELP_TEXT = (
    "How a row whose model call failed is scored. Omitted, the row gets no "
    'score and stays out of averages; "zero" scores it 0; "exclude" marks it '
    "left out of scores. Experiment run settings are on by default. When a "
    "server turns them off, a create request that sends this field is "
    "refused (HTTP 400)."
)
SHARED_SCOPE_HELP_TEXT = (
    "Experiment run settings are on by default. When a server turns them off, "
    "a create request that sends this field is refused (HTTP 400) and "
    "experiment detail responses leave it out."
)
# What each per-row limit does on the model call, in the API's words.
LIMITS_HELP_TEXT = (
    "Per-row limits. tokens caps each model call's reply to the tokens the row "
    "has left; messages counts the messages sent on each model call plus its "
    "reply, summed over the row; cost_usd caps each reply to the price figure "
    "the row has left, from the model's per-token price. A call that would go "
    "over a limit is not sent, and a row whose reported usage goes over one "
    "stops with an error naming it. Token and price limits need a model with a "
    "known per-token price (cost_usd) and a provider that reports usage. "
    "timeout_s is checked before and after each model call, not during one. "
    "Experiment run settings are on by default. When a server turns them off, "
    "a create request that sends this field is refused (HTTP 400) and "
    "experiment detail responses leave it out."
)


@pytest.mark.parametrize(
    ("field_name", "expected_help_text"),
    (
        ("row_ids", REQUEST_REJECTION_HELP_TEXT),
        ("sample", SHARED_SCOPE_HELP_TEXT),
        ("metadata", METADATA_HELP_TEXT),
        ("error_policy", ERROR_POLICY_HELP_TEXT),
        ("limits", LIMITS_HELP_TEXT),
    ),
)
def test_scope_request_help_text_documents_enablement(
    settings, field_name, expected_help_text
):
    settings.EXPERIMENT_SCOPE_ENABLED = True

    field = ExperimentCreateV2Serializer().fields[field_name]

    assert field.help_text == expected_help_text


@pytest.mark.parametrize(
    ("serializer_class", "expected"),
    (
        (ExperimentSampleSerializer, SHARED_SCOPE_HELP_TEXT),
        (ExperimentLimitsSerializer, LIMITS_HELP_TEXT),
    ),
)
def test_scope_shared_definition_description_documents_enablement(
    serializer_class, expected
):
    assert serializer_class.Meta.swagger_schema_fields["description"] == expected
