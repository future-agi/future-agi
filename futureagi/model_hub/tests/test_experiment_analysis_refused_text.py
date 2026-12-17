"""Provider or tool text that says "refused" is still a failure.

Only FA's structured refusal (status "refused" or an error with type
"refusal") lands in the refused bucket; message text never does.
"""

import pytest

from model_hub.services.experiment_analysis import (
    ERROR,
    RunItemRecord,
    is_refusal_error,
    summarize_run_items,
)
from tfc.utils.refusals import is_refusal_body

PROVIDER_ERRORS = [
    "The provider refused the request",
    "content refused by policy",
    {"message": "The provider refused the request"},
    {"type": "provider_error", "message": "content refused by policy"},
    {"code": "refused", "detail": "Upstream refused the call."},
    {"error": "refusal"},
    {"error": {"type": "provider_error", "message": "refused"}},
    {"type": "Refusal", "message": "model said no"},
]


@pytest.mark.parametrize("error", PROVIDER_ERRORS)
def test_provider_text_saying_refused_is_counted_as_failed(error):
    summary = summarize_run_items(
        [
            RunItemRecord("ok", score=1.0),
            RunItemRecord("provider", status="failed", error=error),
        ]
    )

    assert summary.failed_count == 1
    assert summary.refused_count == 0
    assert summary.status_counts == {"completed": 1, "failed": 1}
    assert summary.score_status_counts[ERROR] == 1
    assert summary.error_rate == 0.5


@pytest.mark.parametrize("error", PROVIDER_ERRORS)
def test_provider_text_saying_refused_is_not_a_refusal_envelope(error):
    assert is_refusal_error(error) is False
    assert is_refusal_body(error) is False
