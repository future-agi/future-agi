"""
Retry policies for Temporal activities.

Different activities have different retry requirements based on their
failure modes and idempotency characteristics.
"""

from datetime import timedelta

from temporalio.common import RetryPolicy

# =============================================================================
# Database Operations
# =============================================================================

DB_RETRY_POLICY = RetryPolicy(
    # Retry up to 3 times for transient DB errors
    maximum_attempts=3,
    # Start with 1 second delay
    initial_interval=timedelta(seconds=1),
    # Cap at 30 seconds between retries
    maximum_interval=timedelta(seconds=30),
    # Exponential backoff
    backoff_coefficient=2.0,
    # Don't retry on validation errors
    non_retryable_error_types=[
        "ValueError",
        "JudgeTemplateRenderError",
        # A catalog miss and a missing provider key are ValueError
        # subclasses; the names match exactly.
        "ModelNotInCatalog",
        "MissingProviderKeyError",
        "ValidationError",
        "HostedRunnerBuildError",
    ],
)


# Durable finalize writes: no low attempt cap — bounded by the activity's
# schedule_to_close_timeout with exponential backoff so transient database
# blips never drop or downgrade a completed run's finalize.
FINALIZE_DB_RETRY_POLICY = RetryPolicy(
    maximum_attempts=0,
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(minutes=2),
    backoff_coefficient=2.0,
    non_retryable_error_types=[
        "ValueError",
        "JudgeTemplateRenderError",
        "ModelNotInCatalog",
        "MissingProviderKeyError",
        "ValidationError",
        "HostedRunnerBuildError",
    ],
)


# =============================================================================
# Provider API Calls (VAPI, etc.)
# =============================================================================

PROVIDER_RETRY_POLICY = RetryPolicy(
    # Retry up to 3 times for provider API errors
    maximum_attempts=3,
    # Start with 5 second delay (provider rate limits)
    initial_interval=timedelta(seconds=5),
    # Cap at 1 minute between retries
    maximum_interval=timedelta(minutes=1),
    # Exponential backoff
    backoff_coefficient=2.0,
    # Don't retry on client errors (4xx) or config/validation errors
    non_retryable_error_types=[
        "ProviderAuthenticationError",
        "ProviderValidationError",
        "InsufficientBalanceError",
        "ValueError",
        "JudgeTemplateRenderError",
        # A catalog miss and a missing provider key are ValueError
        # subclasses; the names match exactly.
        "ModelNotInCatalog",
        "MissingProviderKeyError",
    ],
)


# =============================================================================
# Workflow Signals
# =============================================================================

SIGNAL_RETRY_POLICY = RetryPolicy(
    # More retries for signals (they're critical for coordination)
    maximum_attempts=5,
    # Start fast (500ms) - signals should be quick
    initial_interval=timedelta(milliseconds=500),
    # Cap at 5 seconds
    maximum_interval=timedelta(seconds=5),
    # Exponential backoff to avoid overwhelming target workflow
    backoff_coefficient=2.0,
)


# =============================================================================
# Evaluation Activities
# =============================================================================

EVAL_RETRY_POLICY = RetryPolicy(
    # Only retry twice for evaluations (they're expensive)
    maximum_attempts=2,
    # Start with 30 second delay
    initial_interval=timedelta(seconds=30),
    # Cap at 2 minutes
    maximum_interval=timedelta(minutes=2),
    # Exponential backoff
    backoff_coefficient=2.0,
    # Don't retry on evaluation logic errors
    non_retryable_error_types=["EvalConfigurationError", "JudgeTemplateRenderError"],
)


# =============================================================================
# Phone Number Pool
# =============================================================================

PHONE_RETRY_POLICY = RetryPolicy(
    # Retry many times for phone acquisition (phones may take a while to be released)
    maximum_attempts=30,
    # Start with 10 second delay (give time for phones to be released)
    initial_interval=timedelta(seconds=10),
    # Cap at 30 seconds (don't wait too long between attempts)
    maximum_interval=timedelta(seconds=30),
    # Linear-ish backoff (1.2x) to keep attempts frequent
    backoff_coefficient=1.2,
)


# =============================================================================
# No Retry Policy
# =============================================================================

NO_RETRY_POLICY = RetryPolicy(
    # Single attempt - for activities that handle their own retries
    # or where retries don't make sense (e.g., monitoring loops)
    maximum_attempts=1,
)

# =============================================================================
# Hosted Simulation Runner Activities
# =============================================================================

HOSTED_RUNNER_RETRY_POLICY = RetryPolicy(
    # Retry transient worker restarts or deploys (e.g., heartbeat timeout) while
    # bounding total attempts so persistent failures do not loop indefinitely.
    maximum_attempts=3,
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(seconds=30),
    backoff_coefficient=2.0,
    non_retryable_error_types=[
        "ValueError",
        "HostedRunnerBuildError",
        "hosted_run_budget_missing",
        "hosted_run_invalid_job_storage_key",
        "hosted_run_invalid_job_payload",
        "did_lease_required",
        "inbound_originator_requires_leased_did",
        "leased_slot_requires_room",
    ],
)


# =============================================================================
# Provider Call Result Reads
# =============================================================================

RESULT_READ_RETRY_POLICY = RetryPolicy(
    # No attempt cap: the read's schedule-to-close timeout bounds the window.
    # Each attempt makes one GET, so rate limiting is ridden out by backoff.
    maximum_attempts=0,
    # Start with 5 second delay (provider rate limits)
    initial_interval=timedelta(seconds=5),
    # Cap at 1 minute between retries
    maximum_interval=timedelta(minutes=1),
    # Exponential backoff
    backoff_coefficient=2.0,
    # A permanent answer (a wrong or missing call id, a redirect, a 4xx other
    # than 408 and 429) cannot change on a retry.
    non_retryable_error_types=[
        "VapiPermanentCallDataFetchError",
        "VapiCallIdentityError",
    ],
)
