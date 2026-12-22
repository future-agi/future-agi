"""
Constants for Temporal call execution workflows.

These constants control workflow behavior, queue routing, and scalability limits.
"""

import os

# =============================================================================
# Task Queues
# =============================================================================

# Default queue: polled by every generic worker, including the standalone embedded worker
QUEUE_DEFAULT = "default"

# Small queue: Lightweight, quick operations
# - Dispatch signals, slot management
# - Phone number acquire/release
# - Status updates
QUEUE_S = "tasks_s"

# Large queue: Standard operations
# - Workflows (TestExecution, CallExecution)
# - Call provider API calls
# - Call monitoring (long-running)
# - Database operations
QUEUE_L = "tasks_l"

# XL queue: Resource-intensive operations
# - Evaluations (high CPU/memory)
# - LLM calls
# - Eval summary generation
QUEUE_XL = "tasks_xl"

# Hosted-runner queue: platform-triggered SDK execution
# - SimulationRunnerWorkflow + hosted_runner activities
# - Polled by the dedicated simulation-runner worker, which spawns the
#   released Agent Learning Kit as a child process (plan §9.1)
QUEUE_RUNNER = "simulation_runner"
QUEUE_RUNNER_LAUNCH = "simulation_runner_launch"
QUEUE_RUNNER_POLL = "simulation_runner_poll"

HOSTED_HARNESS_LAUNCH_TIMEOUT_SECONDS = 45 * 60
HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS = 120
HOSTED_HARNESS_LAUNCH_HEARTBEAT_FACTOR = 4

HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS = 15
HOSTED_HARNESS_POLL_MAX_INTERVAL_SECONDS = 60
HOSTED_HARNESS_POLL_QUIET_THRESHOLD = 1
HOSTED_HARNESS_POLL_DEADLINE_ACTIVE_WINDOW_SECONDS = 120

# How long one agent reading or scan activity may run: sandbox, upload, the
# reading itself and clean-up.
READING_ACTIVITY_TIMEOUT_SECONDS = 3000


# =============================================================================
# Scalability Constants
# =============================================================================

# Number of child workflows to launch in parallel batches
# Higher = faster startup, but more memory pressure
LAUNCH_BATCH_SIZE = 50

# Number of child workflows to launch before pausing to let agent workers
# accept dispatches.  Prevents thundering-herd 503s from LiveKit when many
# calls are initiated simultaneously.
LAUNCH_SUB_BATCH_SIZE = int(os.getenv("LAUNCH_SUB_BATCH_SIZE", "10"))

# Seconds to sleep between sub-batches during child workflow launch.
LAUNCH_SUB_BATCH_DELAY_SECONDS = float(
    os.getenv("LAUNCH_SUB_BATCH_DELAY_SECONDS", "5.0")
)

# History events before TestExecutionWorkflow checkpoints via continue-as-new
# Temporal recommends staying under 10,000 events for performance
CONTINUE_AS_NEW_THRESHOLD = 500

# History events before CallDispatcherWorkflow checkpoints
# Lower threshold since dispatcher is busier with many signals
DISPATCHER_CONTINUE_AS_NEW_THRESHOLD = 2000

# Maximum calls per orchestrator before partitioning
# Temporal recommends max ~1000 child workflows per parent
MAX_CALLS_PER_ORCHESTRATOR = 500

# D15: the run budget belongs to the child (its own summed deadline, mirrored
# in child_run_seconds); this only covers spawn/lease/upload around it, so a
# parent timeout never becomes the binding limit on a job's own row budget.
HOSTED_RUNNER_PARENT_SLACK_SECONDS = int(
    os.getenv("HOSTED_RUNNER_PARENT_SLACK_SECONDS", "600")
)

# Chat jobs carry no voice params, so there's no child deadline to derive
# from (D15); kept as its own constant, not env-driven (C9 forbids a second
# hosted-runner timeout env var), so it can't silently re-widen via env.
HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS = 65 * 60

# Mirrors services.hosted_runner._CHAT_MODE. Duplicated here (rather than
# imported) because the workflow sandbox must not import the Django-backed
# services module; this module has no such import, so it's safe there.
HOSTED_RUNNER_CHAT_MODE = "chat"


# "Fix my agent": the fallback wait between looks at the engine. Terminal transitions wake the
# workflow immediately via the ``ended`` signal; this timer is the liveness safety net for
# silent engine deaths, budget exhaustion, deadlines, and sandbox lease renewal
# (LEASE_SECONDS = 1200s). Worst-case budget/deadline detection moves from 120s to 240s.
AGENT_FIX_WATCH_TICK_SECONDS = 240
# A fix's first step on a run with too few failing cases: the builder writes the variations
# within the first cap, then the base version's run on them ends within that run's own time
# limit and the grace, for the run to start and report. The step's time is its own, not
# the fix's.
AGENT_FIX_VARIATIONS_WRITE_MINUTES = 60
AGENT_FIX_VARIATIONS_RUN_GRACE_MINUTES = 15
AGENT_FIX_VARIATIONS_TICK_SECONDS = 60
# Run Epoch from an Error Feed issue: the wait between looks at its baseline run.
AGENT_FIX_ISSUE_TICK_SECONDS = 60
# Sandbox-free verify-change run: wait between looks at its check run.
AGENT_FIX_VERIFY_TICK_SECONDS = 15
# Evidence import private reproduce run: wait between looks at chunk runs.
EVIDENCE_REPRODUCE_TICK_SECONDS = 30


# =============================================================================
# Rate Limits (Defaults)
# =============================================================================

# Application-wide concurrent call limit
DEFAULT_APP_LIMIT = int(os.getenv("DEFAULT_APP_LIMIT", "100"))

# Per-organization concurrent call limit
DEFAULT_ORG_LIMIT = int(os.getenv("DEFAULT_ORG_LIMIT", "25"))


# =============================================================================
# Timeouts (in seconds)
# =============================================================================

# Maximum duration for a single call (30 minutes)
MAX_CALL_DURATION_SECONDS = 30 * 60

# Stale slot threshold: slots active longer than this are auto-released by the
# dispatcher reaper. Must exceed worst-case legitimate hold time:
# call_duration (30 min) + overhead = ~35 min.
# Using 40 minutes to match the phone number dispatcher.
STALE_SLOT_THRESHOLD_SECONDS = 40 * 60  # 40 minutes

# Threshold once calls may run to their configured max (up to 180 min), used
# for both dispatch slots and phone numbers. The call workflow stops waiting at
# 4 h at most, so a live call never outlasts that; the extra 15 min covers time
# spent before the call starts.
LONG_CALL_STALE_SLOT_THRESHOLD_SECONDS = 4 * 60 * 60 + 15 * 60

# How often the dispatcher runs the stale slot reaper (every N main loop iterations).
# At 0.5s per iteration, 120 iterations ≈ every 60 seconds.
# Used by the old polling path only.
STALE_SLOT_REAP_INTERVAL = 120

# How often the call dispatcher runs the stale slot reaper (in seconds).
# Used by the signal-driven path (time-based instead of counter-based).
STALE_SLOT_REAP_INTERVAL_SECONDS = 60

# Poll interval for call status monitoring
CALL_MONITOR_POLL_INTERVAL_SECONDS = 20

# When transcript is unavailable, allow evals/CSAT only if call audio duration
# is above this threshold.
# NOTE: Kept as a code constant (not env-driven) because workflows replay and
# must remain deterministic across worker restarts/deploys.
MIN_DURATION_SECONDS_WITHOUT_TRANSCRIPT = 5

# Heartbeat timeout for long-running activities
MONITOR_HEARTBEAT_TIMEOUT_SECONDS = 60


# =============================================================================
# Workflow IDs
# =============================================================================

# Singleton workflow ID for the call dispatcher
DISPATCHER_WORKFLOW_ID = "call-dispatcher-singleton"

# Prefix for test execution workflow IDs
TEST_EXECUTION_WORKFLOW_ID_PREFIX = "test-exec"

# Prefix for call execution workflow IDs
CALL_EXECUTION_WORKFLOW_ID_PREFIX = "call-exec"

# Prefix for rerun coordinator workflow IDs
RERUN_COORDINATOR_WORKFLOW_ID_PREFIX = "rerun-coord"

# Prefix for hosted simulation-runner workflow IDs
SIMULATION_RUNNER_WORKFLOW_ID_PREFIX = "sim-runner"

# Prefix for rerun call execution workflow IDs (includes timestamp for uniqueness)
RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX = "call-exec-rerun"


# =============================================================================
# Phone Number Dispatcher
# =============================================================================

# Singleton workflow ID for the phone number dispatcher
PHONE_NUMBER_DISPATCHER_WORKFLOW_ID = "phone-number-dispatcher-singleton"

# History events before PhoneNumberDispatcherWorkflow checkpoints
PHONE_NUMBER_DISPATCHER_CONTINUE_AS_NEW_THRESHOLD = 2000

# Per-organization concurrent phone number limit
DEFAULT_PHONE_ORG_LIMIT = int(os.getenv("DEFAULT_PHONE_ORG_LIMIT", "25"))

# Stale phone number threshold: phone held longer than this is auto-released.
# Max call duration is 30 minutes, plus 10 minute buffer = 40 minutes. Kept for
# replaying older histories; newer ones use LONG_CALL_STALE_SLOT_THRESHOLD_SECONDS.
STALE_PHONE_NUMBER_THRESHOLD_SECONDS = 40 * 60  # 40 minutes

# How often the phone dispatcher runs the stale reaper (in seconds).
STALE_PHONE_NUMBER_REAP_INTERVAL_SECONDS = 60

# How often the phone dispatcher syncs available phone count from DB (in seconds).
PHONE_NUMBER_SYNC_INTERVAL_SECONDS = 300  # 5 minutes

# How long the deferred hosted harness cancel workflow retries cleanup.
HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES = 30
