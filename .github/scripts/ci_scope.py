"""Whole-suite impact policy. Execute the blob from the event's immutable base.

No file-list API or per-test dependency guesses. Bytes are significant: Git paths
can contain newlines and need not be UTF-8. Unknown inputs widen the plan.
"""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from functools import cache
from pathlib import Path

VERSION = 1
# Repository metadata, not application or CI inputs. Do not exempt docs/**:
# only a pull request into dev leaves BACKEND_FREE paths to the merge queue.
METADATA = {b".git-blame-ignore-revs", b"BRANCH_NAMING_CONVENTION.md"}
# Trees the backend suite does not test. A pull request into dev that changes
# only these (and nothing in BACKEND_READS) leaves the backend suite to the
# merge queue, which runs it in full on every group.
BACKEND_FREE = ("frontend/**", "docs/**", "e2e/**", "*.md")
# What the backend suite reads from those trees. test_ci_scope.py fails when
# a backend source names an existing path there (a quoted "frontend/..."
# literal, or a ROOT / "frontend" / ... chain) that this list does not cover.
# A path built another way is not seen; the merge queue still tests it.
# README.md and docs/readme/ link into the configuration reference, whose
# anchors tests/test_env_reference.py checks in every tracked file.
BACKEND_READS = (
    "INSTALLATION.md",
    "README.md",
    # agentcc/tests/test_mcp_service_provisioning.py reads the attach contract.
    "docs/gateway/connectors/omega-ee-attach.md",
    # tests/test_oss_seamless_upgrade_migration.py runs its SQL and shell check.
    "docs/ops/guardrail-credential-blob-check.md",
    "docs/readme/**",
    # simulate/tests/test_rl_billing_staging_lane.py checks the fixture runbook.
    "docs/rl-billing-staging-fixture.md",
    # simulate/tests/test_harness_state_machine_matrix.py loads and runs it.
    "e2e/lib/customize_park_seed.py",
    # simulate/tests/test_e2e_seed_chat_eval.py loads and runs it.
    "e2e/lib/harness_environment_seed.py",
    "e2e/lib/managed-mock-background.py",
    # typesafe-live-provisioning.mjs imports these two.
    "e2e/lib/typesafe-*.ts",
    "e2e/scripts/typesafe-live-provisioning.mjs",
    "e2e/stack/**",
    "frontend/Dockerfile*",
    "frontend/docker-entrypoint.sh",
    "frontend/src/api/contracts/**",
    # simulate/tests/test_agent_fix_quotas.py checks OUR_FAILURES parity.
    "frontend/src/api/simulate-environments/fixRuns.js",
    "frontend/src/api/skills/**",
    # agentcc/tests/test_provider_catalog.py compares the page's provider lists.
    "frontend/src/components/custom-model-dropdown/KeysHelper.js",
    "frontend/src/generated/**",
    # ee/falcon_ai/tests/test_prompt_builder.py reads its list of dashboard links.
    "frontend/src/routes/sections/__tests__/dashboard-routes.test.jsx",
    # model_hub/tests/test_derived_metrics.py loads it.
    "frontend/src/sections/common/DerivedMetrics/__tests__/derived-metric-conformance.json",
    "frontend/src/sections/dashboards/__tests__/fixtures/**",
    "frontend/src/sections/derived-metrics/__tests__/fixtures/**",
    "frontend/src/sections/evals/components/SimulationTestMode.jsx",
    "frontend/src/sections/evals/constant.js",
    # agentcc/tests/test_provider_catalog.py, as above.
    "frontend/src/sections/gateway/providers/byok-presets.js",
    "frontend/src/sections/gateway/providers/utils.js",
    "frontend/src/sections/omega/embed/reauth-stepup.js",
    # tracer/tests/test_why_tool_lane.py checks its tool proof against it.
    "frontend/src/sections/topics/why/__tests__/toolControl.json",
)
# What every backend test loads or runs on: a change here reaches every test.
# ci_impact.py reads this tuple too.
GLOBAL_INPUTS = (
    "deploy/clickhouse/**",
    "futureagi/conftest.py",
    "futureagi/pytest.ini",
    "futureagi/tfc/settings/**",
    "futureagi/pyproject.toml",
    "futureagi/uv.lock",
    "futureagi/requirements*.txt",
    "futureagi/docker-compose.test.yml",
    "futureagi/.ci/**",
    ".github/actions/backend-test-packages/**",
    ".github/actions/checkout-ee/**",
    ".github/actions/release-pointer/**",
    ".github/workflows/backend-ci.yml",
    ".github/scripts/ci_scope.py",
)
# The Metrics suite's inputs. Its modules live in futureagi/tracer/tests
# (METRICS_SUITE_MODULES in its conftest.py), so the suite owns the tracer
# app, plus the frontend fixtures its tests compare against. The licensing
# and usage paths its requires_ee cases exercise stay too: a pull request a
# person enqueues alone gets no other internal run before the queue, which
# runs without the private package. The rest are the global inputs. A pull
# request into dev that changes none of these leaves the Metrics legs to its
# rollup and the merge queue.
METRICS_INPUTS = (
    "futureagi/tracer/**",
    "frontend/src/sections/dashboards/__tests__/fixtures/**",
    "frontend/src/sections/derived-metrics/__tests__/fixtures/**",
    "futureagi/ee/usage/**",
    "futureagi/tfc/capabilities/**",
    "futureagi/tfc/licensing/**",
) + GLOBAL_INPUTS
# The batch train's rollup branches (devflow_approval.TRAIN_BRANCH_PREFIX).
# Trusting the name only adds tests: a rollup runs the full suite.
ROLLUP_PREFIX = "chore/devflow-train-"
PIN_INPUTS = {
    b"futureagi/code-executor/Dockerfile.base",
    b"futureagi/code-executor/requirements.sandbox.txt",
}
SUITES = ("backend", "metrics", "any", "collector", "ordinary_update")
# The artifact Backend CI's candidate-receipt job uploads on a green run.
BACKEND_RECEIPT = "ci-candidate-backend-attempt-{}"
# The workflow's push path list (test_ci_scope.py keeps the two equal). A merge
# group selects Update CI's ordinary jobs on it (update_ci_group_relevant).
# Pull requests start the workflow on dev's list, this list without the
# host-update API contracts, and select the ordinary jobs on
# UPDATE_CI_PR_PATHS below.
UPDATE_CI_PATHS = (
    "bin/update",
    "deploy/update/**",
    "api_contracts/host-update/**",
    "deploy/tests/test_update_*.py",
    "deploy/tests/update_e2e/**",
    "scripts/generate_update_manifest.py",
    "scripts/check_update_safety.py",
    "**/*.py",
    "**/*.go",
    "**/*.sql",
    "**/*.sh",
    "bin/**",
    "scripts/**",
    "deploy/**",
    "fi-collector/**",
    "agentcc-gateway/**",
    "docker-compose*.yml",
    "futureagi/**",
    "bin/lib/**",
    ".github/workflows/backend-ci.yml",
    "docker-compose.yml",
    "docker-compose.distributed.yml",
    "deploy/docker-compose.production.yml",
    "deploy/docker-compose.host-status.standalone.yml",
    "deploy/docker-compose.host-status.distributed.yml",
    "bin/install",
    "deploy/setup.sh",
    ".env.example",
    "deploy/.env.production.example",
    "deploy/env-reference.toml",
    ".gitignore",
    "**/.dockerignore",
    "**/*.dockerignore",
    "**/Dockerfile*",
    ".github/actions/setup-helm-tools/**",
    ".github/workflows/release-update-manifest.yml",
    ".github/workflows/release-images.yml",
    ".github/workflows/update-ci.yml",
    ".github/workflows/build-image-multiarch.yml",
    ".github/workflows/helm-release.yml",
    "agentcc-gateway/config.example.yaml",
    "deploy/clickhouse/users.d/**",
    "deploy/standalone/clickhouse/**",
    "futureagi/.ci/clickhouse-storage-policy.xml",
    "futureagi/config/peerdb/temporal-dynamicconfig.yaml",
    "futureagi/scripts/property_catalog_oss/**",
    "futureagi/tracer/services/clickhouse/v2/observed_catalog/**",
    ".gitattributes",
)
# What a pull request selects Update CI's ordinary jobs on: what those jobs
# read. The push list without its whole-language and whole-product globs, plus
# the product files the update tests read by name. test_ci_scope.py derives the
# jobs' inputs from their code and fails on one this list drops.
# The static gate also scans every tracked file (scripts/check_update_safety.py
# --static and test_update_safety_gate.py). Backend CI's required update-safety
# job runs both on every pull request with a diff, so the pull request's own
# Update CI run does not repeat that scan for backend-only changes.
UPDATE_CI_PR_DROPPED = {
    "**/*.py",
    "**/*.go",
    "**/*.sql",
    "**/*.sh",
    "scripts/**",
    "fi-collector/**",
    "agentcc-gateway/**",
    "futureagi/**",
}
UPDATE_CI_PR_PATHS = tuple(
    path for path in UPDATE_CI_PATHS if path not in UPDATE_CI_PR_DROPPED
) + (
    "scripts/*update*",
    ".github/scripts/ci_scope.py",
    "agentcc-gateway/.gitignore",
    "futureagi/.env.example",
    "futureagi/.gitignore",
    "futureagi/docker-compose*.yml",
    "futureagi/entrypoint.sh",
    "futureagi/manage.py",
    # The scheduled safety job compares the tree with the newest release.
    "futureagi/.ci/released_migrations.py",
    # test_update_usage_pending_scope.py reads every migration.
    "futureagi/**/migrations/*.py",
    # test_gateway_token_rotation.py compares bin/update's list of published
    # gateway tokens with the gateway's and the app's.
    "agentcc-gateway/internal/config/admin_token.go",
    "futureagi/agentcc/admin_token.py",
    # Product files the update tests read from the checkout: the seeded models
    # (deploy/tests/reference_inventory_sources.py MODEL_FILES) and the files
    # test_execution.py imports, which this list's derivation follows.
    "futureagi/ee/usage/models/usage.py",
    "futureagi/model_hub/models/annotation_queues.py",
    "futureagi/model_hub/models/develop_annotations.py",
    "futureagi/model_hub/models/develop_dataset.py",
    "futureagi/model_hub/models/evals_metric.py",
    "futureagi/model_hub/models/score.py",
    "futureagi/simulate/models/agent_definition.py",
    "futureagi/simulate/models/scenarios.py",
    "futureagi/simulate/models/simulator_agent.py",
    "futureagi/simulate/models/test_execution.py",
    "futureagi/tfc/host_updates/status.py",
    "futureagi/tfc/utils/base_model.py",
    "futureagi/tracer/models/custom_eval_config.py",
    "futureagi/tracer/models/eval_task.py",
    "futureagi/tracer/models/observation_span.py",
    "futureagi/tracer/models/project.py",
    "futureagi/tracer/models/trace.py",
    "futureagi/tracer/models/trace_error_analysis.py",
    "futureagi/tracer/models/trace_investigation.py",
    "futureagi/tracer/models/trace_session.py",
    "tests/slots/test_*.py",
)


@cache
def glob_regex(pattern):
    """A GitHub path filter pattern against a path: ** crosses directories, * does not."""
    out = ""
    at = 0
    while at < len(pattern):
        if pattern.startswith("**/", at):
            out, at = out + "(?:.*/)?", at + 3
        elif pattern.startswith("**", at):
            out, at = out + ".*", at + 2
        elif pattern[at] == "*":
            out, at = out + "[^/]*", at + 1
        else:
            out, at = out + re.escape(pattern[at]), at + 1
    return re.compile(out, re.DOTALL)


def glob_match(pattern, path):
    return glob_regex(pattern).fullmatch(path) is not None


# The entitled stack is independent of the ordinary E2E matrix and its labels.
# Source publication and re-evaluation: the driver also imports project, span
# and eval models; both grouping publication and the evaluator record issue events.
ERROR_FEED_SOURCE = """
futureagi/tracer/apps.py futureagi/tracer/urls.py futureagi/tracer/views/feed/**
futureagi/tracer/**/*feed* futureagi/tracer/services/feed_alerts/**
futureagi/tracer/services/grouping/** futureagi/tracer/**/*grouping* futureagi/tracer/**/*cluster*
futureagi/tracer/**/*investigation* futureagi/tracer/**/*scan* futureagi/tracer/**/*error_analysis*
futureagi/tracer/models/project.py futureagi/tracer/models/observation_span.py
futureagi/tracer/models/custom_eval_config.py futureagi/tracer/models/instant_eval.py
futureagi/tracer/models/observability_provider.py futureagi/model_hub/models/evals_metric.py
futureagi/tracer/queries/__init__.py futureagi/tracer/utils/semantic_conventions.py
futureagi/tracer/services/clickhouse/** futureagi/tracer/migrations/** futureagi/tracer/ee_boundary.py
futureagi/agentic_eval/core/database/ch_vector.py futureagi/agentic_eval/core/embeddings/embedding_manager.py
futureagi/integrations/models/** futureagi/integrations/services/credentials.py futureagi/integrations/services/slack_service.py
futureagi/tfc/temporal/**
""".split()

# Workspace policy reads, revision conflicts and actor provisioning use common
# request/role resolution, account creation, login, invitations and API keys.
ERROR_FEED_ACTORS = """
futureagi/accounts/authentication.py futureagi/accounts/urls.py futureagi/accounts/utils.py
futureagi/accounts/management/commands/create_user.py futureagi/accounts/apps.py
futureagi/accounts/models/** futureagi/accounts/migrations/** futureagi/accounts/signals/**
futureagi/accounts/services/default_workspace.py futureagi/accounts/services/workspace*.py
futureagi/accounts/services/organization_access.py futureagi/accounts/services/member_role_service.py
futureagi/accounts/services/token_service.py futureagi/accounts/services/simulate_access.py
futureagi/accounts/templates/** futureagi/accounts/serializers/**
futureagi/accounts/views/user.py futureagi/accounts/views/keys.py futureagi/accounts/views/signup.py
futureagi/accounts/views/workspace.py futureagi/accounts/views/rbac_views.py
futureagi/tfc/constants/** futureagi/tfc/permissions/** futureagi/tfc/middleware/**
futureagi/tfc/utils/api_contracts.py futureagi/tfc/utils/api_serializers.py futureagi/tfc/utils/api_errors.py
futureagi/tfc/utils/general_methods.py futureagi/tfc/utils/error_codes.py futureagi/tfc/utils/base_model.py
futureagi/tfc/utils/email.py futureagi/tfc/utils/email_unsubscribe.py futureagi/tfc/utils/audit.py futureagi/tfc/urls.py futureagi/tfc/ee_loader.py futureagi/tfc/ee_gating.py
futureagi/tfc/settings/** futureagi/tfc/capabilities/** futureagi/tfc/management/commands/bootstrap_install.py
futureagi/tracer/views/_license.py futureagi/tfc/licensing/types.py futureagi/ee/licensing/** futureagi/ee/usage/**
""".split()

# The settings and conflict dialogs run inside the scoped UI and its project picker.
ERROR_FEED_PATHS = ERROR_FEED_SOURCE + ERROR_FEED_ACTORS + """
frontend/src/pages/dashboard/error-feed/** frontend/src/api/errorFeed/**
frontend/src/components/ComplexFilter/numeric-input.ts
frontend/src/routes/** frontend/src/components/capability-gate/** frontend/src/hooks/useCapabilities.*
frontend/src/components/custom-dialog/** frontend/src/components/FormTextField/** frontend/src/api/contracts/api-surface*
frontend/src/contexts/OrganizationContext.* frontend/src/contexts/WorkspaceContext.* frontend/src/auth/context/jwt/**
frontend/src/components/tooltip/** frontend/src/components/iconify/** frontend/src/utils/axios.js
frontend/src/components/page-header/** frontend/src/components/svg-color/** frontend/src/components/snackbar/**
frontend/src/api/project/observe-project-list.js frontend/src/utils/queryReadState.* frontend/src/config/runtime_limits.js
futureagi/tracer/views/project.py futureagi/tracer/queries/projects.py futureagi/tracer/serializers/project.py
fi-collector/** agentcc-gateway/** futureagi/code-executor/**
futureagi/Dockerfile* futureagi/.dockerignore futureagi/docker/** futureagi/bin/**
futureagi/entrypoint.sh futureagi/requirements.txt futureagi/uv.lock futureagi/pyproject.toml
futureagi/.ci/lock_wheels.py futureagi/.ci/clickhouse-storage-policy.xml
futureagi/scripts/property_catalog_oss/** futureagi/config/peerdb/** deploy/clickhouse/**
frontend/Dockerfile* frontend/.dockerignore frontend/*.sh frontend/*.conf
frontend/vite.config.js frontend/package.json frontend/yarn.lock
bin/e2e bin/lib/build-local.sh docker-compose.distributed.yml scripts/reclaim-runner-disk.sh
e2e/flows/error-feed/** e2e/harness/**/*.spec.ts e2e/error-feed-cases.json
e2e/lib/** e2e/drivers/** e2e/scripts/*error-feed* e2e/stack/**
e2e/package.json e2e/yarn.lock e2e/playwright.config.ts e2e/tsconfig.json
.github/scripts/ci_scope.py .github/workflows/e2e-ci.yml
""".split()

# Shared code the Error Feed legs also exercise: the tracer models and
# ClickHouse services, accounts and tfc plumbing, the frontend shell and the
# other services. An ordinary pull request into dev leaves these to its
# rollup and the merge queue, which run the legs on ERROR_FEED_PATHS.
ERROR_FEED_SHARED = """
futureagi/tracer/apps.py
futureagi/tracer/models/project.py futureagi/tracer/models/observation_span.py
futureagi/tracer/models/custom_eval_config.py futureagi/tracer/models/instant_eval.py
futureagi/tracer/models/observability_provider.py futureagi/model_hub/models/evals_metric.py
futureagi/tracer/queries/__init__.py futureagi/tracer/utils/semantic_conventions.py
futureagi/tracer/services/clickhouse/** futureagi/tracer/ee_boundary.py
futureagi/agentic_eval/core/database/ch_vector.py futureagi/agentic_eval/core/embeddings/embedding_manager.py
futureagi/integrations/models/** futureagi/integrations/services/credentials.py futureagi/integrations/services/slack_service.py
futureagi/tfc/temporal/**
futureagi/accounts/authentication.py futureagi/accounts/urls.py futureagi/accounts/utils.py
futureagi/accounts/management/commands/create_user.py futureagi/accounts/apps.py
futureagi/accounts/models/** futureagi/accounts/signals/**
futureagi/accounts/services/default_workspace.py futureagi/accounts/services/workspace*.py
futureagi/accounts/services/organization_access.py futureagi/accounts/services/member_role_service.py
futureagi/accounts/services/token_service.py futureagi/accounts/services/simulate_access.py
futureagi/accounts/templates/** futureagi/accounts/serializers/**
futureagi/accounts/views/user.py futureagi/accounts/views/keys.py futureagi/accounts/views/signup.py
futureagi/accounts/views/workspace.py futureagi/accounts/views/rbac_views.py
futureagi/tfc/constants/** futureagi/tfc/permissions/** futureagi/tfc/middleware/**
futureagi/tfc/utils/api_contracts.py futureagi/tfc/utils/api_serializers.py futureagi/tfc/utils/api_errors.py
futureagi/tfc/utils/general_methods.py futureagi/tfc/utils/error_codes.py futureagi/tfc/utils/base_model.py
futureagi/tfc/utils/email.py futureagi/tfc/utils/email_unsubscribe.py futureagi/tfc/utils/audit.py futureagi/tfc/urls.py futureagi/tfc/ee_loader.py futureagi/tfc/ee_gating.py
futureagi/tfc/capabilities/**
futureagi/tracer/views/_license.py futureagi/tfc/licensing/types.py futureagi/ee/licensing/** futureagi/ee/usage/**
frontend/src/components/ComplexFilter/numeric-input.ts
frontend/src/routes/** frontend/src/components/capability-gate/** frontend/src/hooks/useCapabilities.*
frontend/src/components/custom-dialog/** frontend/src/components/FormTextField/** frontend/src/api/contracts/api-surface*
frontend/src/contexts/OrganizationContext.* frontend/src/contexts/WorkspaceContext.* frontend/src/auth/context/jwt/**
frontend/src/components/tooltip/** frontend/src/components/iconify/** frontend/src/utils/axios.js
frontend/src/components/page-header/** frontend/src/components/svg-color/** frontend/src/components/snackbar/**
frontend/src/api/project/observe-project-list.js frontend/src/utils/queryReadState.* frontend/src/config/runtime_limits.js
futureagi/tracer/views/project.py futureagi/tracer/queries/projects.py futureagi/tracer/serializers/project.py
fi-collector/** agentcc-gateway/** futureagi/code-executor/**
""".split()
# What starts the legs on an ordinary pull request into dev: the feature's
# own code, screens, flows and cases, and the global inputs every leg builds
# or boots from (images, lock files, settings, migrations, the e2e harness,
# this policy and the workflow). The list adds back, from the shared globs,
# the files that register the feature (URLs, its capability, its Temporal
# schedule, pool and activities) and what a stack boot installs (BOOT_INPUTS
# and BOOT_FILES: the ClickHouse schema and catalogs, the bootstrap).
ERROR_FEED_PR_PATHS = [p for p in ERROR_FEED_PATHS if p not in ERROR_FEED_SHARED] + """
futureagi/tfc/capabilities/registry.py futureagi/tfc/capabilities/compat.py
futureagi/tfc/temporal/schedules/tracer.py futureagi/tfc/temporal/common/activity_pools.py
futureagi/tfc/temporal/common/registry.py
futureagi/tracer/services/clickhouse/v2/schema/** futureagi/tracer/services/clickhouse/v2/observed_catalog/**
futureagi/tracer/services/clickhouse/v2/apply_schema*.py futureagi/tracer/services/clickhouse/v2/schema_topology.py
futureagi/tracer/services/clickhouse/oss_cdc_install.py futureagi/tracer/services/clickhouse/oss_cdc_bootstrap.py
futureagi/tracer/services/clickhouse/oss_native_bootstrap.py futureagi/tracer/services/clickhouse/oss_outbox_cdc.py
""".split()


def update_ci_relevant(paths):
    """Whether a pull request touches anything Update CI's ordinary jobs read."""
    return any(
        glob_match(pattern, path.decode("utf-8", "surrogateescape"))
        for path in paths
        for pattern in UPDATE_CI_PR_PATHS
    )


def update_ci_group_relevant(paths):
    """Whether a merge group needs Update CI's ordinary jobs.

    The push list, and every CI definition: a workflow, action or script
    under .github/ (this file included) can change what any job runs.
    """
    return any(
        path.startswith(b".github/")
        or any(
            glob_match(pattern, path.decode("utf-8", "surrogateescape"))
            for pattern in UPDATE_CI_PATHS
        )
        for path in paths
    )


# The JSON under deploy/update that the update tool or the qualifier reads at
# run time: a change to one runs both rehearsals. Listed, not inferred: a new
# JSON file there (a review record, say) starts no rehearsal until it is added
# here. test_ci_scope.py derives the set from the names the rehearsal modules
# open and keeps the two equal.
#
# Deliberate runtime-JSON exception (TH-10556): release-policy.json is policy
# data, but scripts/generate_update_manifest.py reads it when the rehearsal
# publisher signs each fixture release, so an edit to it alone changes what
# both rehearsals publish and install. It runs both rehearsals on purpose.
RUNTIME_JSON = {
    b"deploy/update/automatic-layout.json",
    b"deploy/update/backup-proof.schema.json",
    b"deploy/update/compatibility-proof.schema.json",
    b"deploy/update/high-volume-tables.json",
    b"deploy/update/migration-apps.json",
    b"deploy/update/release-manifest.schema.json",
    b"deploy/update/release-policy.json",
}
# Excluded by policy: the static gate (scripts/check_update_safety.py) reads
# these, and the proof inventory still hashes their bytes, but no rehearsal
# outcome depends on their content. Ordinary pull requests edit them to
# record a review.
STATIC_GATE_REGISTERS = {
    b"deploy/update/clickhouse-sources.json",
    b"deploy/update/clickhouse-change-reviews.json",
    b"deploy/update/env-generators.json",
}
# The ClickHouse schema that a boot installs (manage.py bootstrap_install;
# oss_native_bootstrap.py, which selects the native DDL; oss_cdc_bootstrap.py,
# the spans DDL source), and the other
# things only latest-stable -> PR takes from the pull request beside its
# migrations, image builds and settings: the Standalone image's own directory
# and the chart the job packages (CHART, below).
BOOT_INPUTS = (
    b"deploy/standalone/",
    b"futureagi/tracer/services/clickhouse/v2/schema/",
    b"futureagi/tracer/services/clickhouse/v2/observed_catalog/",
    b"futureagi/scripts/property_catalog_oss/",
)
BOOT_FILES = re.compile(
    rb"futureagi/(tfc/management/commands/bootstrap_install"
    rb"|tracer/services/clickhouse/(oss_cdc_install|oss_cdc_bootstrap|oss_native_bootstrap|oss_outbox_cdc"
    rb"|v2/apply_schema[^/]*|v2/schema_topology))\.py"
)
# The chart, as deploy/tests/update_e2e/acceptance.py packages it: without its
# hack/ and ci/ directories and without dot-files. Its prose (Markdown and the
# licence) and its examples/ values are packaged too, as opaque bytes, but
# change nothing the job runs: the rehearsal installs no Helm release and
# applies no example values. Ordinary chart checks still cover examples/.
CHART = b"deploy/helm/futureagi/"
# The updater's two frozen runtime schemas, outside deploy/update.
UPDATER_SCHEMAS = {
    b"api_contracts/host-update/api-response.v1.schema.json",
    b"api_contracts/host-update/public-status.v1.schema.json",
}


def packaged_chart_file(path):
    if not path.startswith(CHART):
        return False
    parts = path[len(CHART) :].split(b"/")
    prose = parts[-1].endswith(b".md") or parts[-1] == b"LICENSE"
    return (
        parts[0] not in (b"hack", b"ci", b"examples")
        and not any(part.startswith(b".") for part in parts)
        and not prose
    )


def matches(patterns, path):
    text = path.decode("utf-8", "surrogateescape")
    return any(glob_match(pattern, text) for pattern in patterns)


def backend_untouched(paths):
    """Whether no path is one the backend suite tests or reads."""

    return all(
        path in METADATA
        or matches(BACKEND_FREE, path)
        and not matches(BACKEND_READS, path)
        for path in paths
    )


def git(*args):
    return subprocess.check_output(["git", *args])


def sha(value):
    if not re.fullmatch(r"[0-9a-f]{40}", value) or value == "0" * 40:
        raise ValueError("missing or invalid event commit")
    return value


def changes(base, head):
    data = git(
        "diff",
        "--no-ext-diff",
        "--no-renames",
        "--ignore-submodules=none",
        "--name-only",
        "-z",
        base,
        head,
        "--",
    )
    if data and not data.endswith(b"\0"):
        raise ValueError("incomplete path list")
    return set(data.split(b"\0")[:-1])


def own_diff(start, head):
    """sha256 of the pull request's own change, from its merge base to its head.

    The raw tree diff names the mode and the whole blob before and after for
    every path the pull request touches, so an equal hash means each of those
    files is byte-identical on both sides, and the set of paths is the same.
    """
    return hashlib.sha256(
        git("diff-tree", "-r", "-z", "--raw", "--full-index", "--no-renames", start, head)
    ).hexdigest()


def carry_source(previous, base, head, digest, metrics):
    """The green run whose backend verdict this push keeps, else None.

    Only when the new head is one merge of the previous head with a commit
    of the base branch, and the pull request's own patch is byte-identical
    to the one that run tested with the private package. The new candidate
    then differs from the tested one only in files the pull request does
    not touch, all from dev, and the merge queue tests those.
    """
    receipt = previous["receipt"]
    before = previous["before"]
    if not isinstance(receipt, dict):
        return None
    expected = {
        "schema": 1,
        "kind": "backend",
        "scope": "internal",
        "pr": previous["pr"],
        "head_sha": before,
        "base_ref": "dev",
        "own_diff_sha256": digest,
        "run_id": previous["run_id"],
        "run_attempt": previous["run_attempt"],
    }
    if any(receipt.get(key) != value for key, value in expected.items()):
        return None
    # A run that skipped the Metrics legs cannot excuse a run that needs them.
    # A pull request with no Metrics input skips them (METRICS_INPUTS).
    if metrics and receipt.get("metrics") is not True:
        return None
    parents = git("show", "-s", "--format=%P", head).decode().split()
    if (
        len(parents) != 2
        or parents[0] != before
        or subprocess.call(["git", "merge-base", "--is-ancestor", parents[1], base])
        != 0
    ):
        return None
    return previous["run_id"]


def previous_receipt(api, repo, before):
    """The receipt of the newest Backend CI pull request run on `before`.

    None unless that run ended green in its latest attempt and recorded
    exactly one receipt whose bytes match the artifact digest.
    """
    root = f"repos/{repo}/actions"
    runs = json.loads(
        api(
            f"{root}/workflows/backend-ci.yml/runs"
            f"?event=pull_request&head_sha={before}&per_page=20"
        )
    )["workflow_runs"]
    run = max(
        (r for r in runs if r["head_sha"] == before and r["event"] == "pull_request"),
        key=lambda r: (r["created_at"], r["id"]),
        default=None,
    )
    if run is None or (run["status"], run["conclusion"]) != ("completed", "success"):
        return None
    name = BACKEND_RECEIPT.format(int(run["run_attempt"]))
    listing = json.loads(api(f"{root}/runs/{int(run['id'])}/artifacts?name={name}"))
    found = [a for a in listing["artifacts"] if a["name"] == name and not a["expired"]]
    if len(found) != 1:
        return None
    raw = api(f"{root}/artifacts/{int(found[0]['id'])}/zip")
    if found[0]["digest"] != "sha256:" + hashlib.sha256(raw).hexdigest():
        return None
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if archive.namelist() != ["receipt.json"]:
            return None
        receipt = json.loads(archive.read("receipt.json"))
    if not isinstance(receipt, dict):
        return None
    return {
        "before": before,
        "run_id": int(run["id"]),
        "run_attempt": int(run["run_attempt"]),
        "receipt": receipt,
    }


def gh_api(endpoint):
    return subprocess.run(
        ["gh", "api", endpoint], capture_output=True, check=True, timeout=20
    ).stdout


def landed_changes(landed, head):
    """A merge group's paths since the target branch's landed tip, or None.

    merge_group.base_sha is the entry ahead in the queue, which has not landed:
    a passing group lands every entry ahead of it too. The workflow resolves
    the landed base (merge base of the target branch and the group head); a
    missing, malformed, unknown or non-ancestor base, or an empty group, is
    unknown impact.
    """
    try:
        sha(landed or "")
        if (
            landed == head
            or subprocess.call(["git", "merge-base", "--is-ancestor", landed, head])
            != 0
        ):
            return None
        return changes(landed, head)
    except (subprocess.CalledProcessError, ValueError):
        return None


def update_safety_declared(commit):
    """Whether a migration at `commit` carries an UPDATE_SAFETY declaration.

    scripts/check_update_safety.py (Backend CI's required update-safety job)
    demands one for every migration that is a risk to an upgrade. A file it
    cannot read counts as declared, so the rehearsal runs.
    """

    def declared(path):
        try:
            source = subprocess.check_output(
                ["git", "cat-file", "blob", commit.encode() + b":" + path],
                stderr=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError:
            return True
        # check_update_safety.py accepts a plain and an annotated assignment.
        return re.search(rb"^UPDATE_SAFETY\s*[:=]", source, re.M) is not None

    return declared


def rehearsal_inputs(paths, declared=lambda path: True):
    """(tooling, built): what the two Real rehearsals take from the candidate.

    tooling is what both execute: bin/update with deploy/update, the
    acceptance driver and every module it imports from scripts/ (the manifest
    generator, the qualifier and its update_rehearsal_* modules;
    test_ci_scope.py walks those imports), the Compose files, and the action
    and workflow that set the jobs up. This file and
    scripts/update-rehearsal-decision.sh are not: Update CI reads both from
    the base, so a candidate's copy never runs in its own rehearsal.

    built is what only latest-stable -> PR takes from the update path: the
    images it builds (Dockerfiles, ignore files, entrypoints), what the boot
    installs, the chart it packages, and a migration that `declared` (an
    UPDATE_SAFETY declaration) marks as a risk to an upgrade. The list is a
    choice, not a derivation: other migrations, the settings, the locked
    dependencies and the rest of the product source are in those images too
    and wait for the push to dev and the nightly run, because a three-hour
    job on every backend change is what this decision exists to avoid.
    """
    tooling = built = False
    for path in paths:
        name = path.rsplit(b"/", 1)[-1]
        tooling |= (
            path
            in {
                b"bin/update",
                b"scripts/generate_update_manifest.py",
                b"scripts/check_update_safety.py",
                b"scripts/rehearse_update_compatibility.py",
                b"scripts/build_update_compatibility_proof.py",
                b"deploy/tests/test_update_e2e_automatic.py",
                b".github/workflows/update-ci.yml",
                *UPDATER_SCHEMAS,
            }
            or re.fullmatch(rb"scripts/update_rehearsal_[^/]*\.py", path) is not None
            or path.startswith(
                (b"deploy/tests/update_e2e/", b".github/actions/setup-helm-tools/")
            )
            or path.startswith(b"deploy/update/")
            and not path.endswith((b".md", b".json"))
            or path in RUNTIME_JSON
            or re.fullmatch(rb"(deploy/)?docker-compose[^/]*\.yml", path, re.DOTALL)
            is not None
        )
        built |= (
            path.startswith(b"futureagi/")
            and b"/migrations/" in path
            and declared(path)
            or name.lower().startswith(b"dockerfile")
            or name.endswith((b".dockerignore", b"entrypoint.sh"))
            or path.startswith(BOOT_INPUTS)
            or packaged_chart_file(path)
            or BOOT_FILES.fullmatch(path) is not None
        )
    return tooling, built


def plan(
    event,
    tested,
    base,
    head,
    mode,
    standalone=False,
    landed=None,
    group_scope=False,
    backend_to_queue=False,
    rollup=False,
    previous=None,
    error_feed_to_rollup=False,
    force_full=False,
):
    sha(tested)
    if git("rev-parse", "HEAD").decode().strip() != tested:
        raise ValueError("checkout does not match event SHA")
    tree = git("rev-parse", "HEAD^{tree}").decode().strip()
    candidate = event in ("merge_group", "pull_request")
    start = None
    paths = None
    digest = None
    if candidate:
        sha(base)
        sha(head)
        # The changes jobs keep full history and test the event merge checkout.
        parents = git("show", "-s", "--format=%P", tested).decode().split()
        if event == "merge_group":
            if (
                head != tested
                or subprocess.call(["git", "merge-base", "--is-ancestor", base, head])
                != 0
            ):
                raise ValueError("merge group head/base mismatch")
            start = base
        elif parents != [base, head]:
            raise ValueError("checkout is not the merge of the event PR endpoints")
        else:
            try:
                roots = git("merge-base", "--all", base, head).decode().split()
                if (
                    len(roots) == 1
                    and git("rev-parse", "--is-shallow-repository").strip() == b"false"
                ):
                    start = roots[0]
            except subprocess.CalledProcessError:
                pass  # Tested identity is known; unknown impact runs the full suite.
        if start:
            try:
                head_paths = changes(start, head)
                # Git may apply the head edit at a path renamed on the base.
                paths = (
                    head_paths | changes(base, tested)
                    if event == "pull_request"
                    else head_paths
                )
            except (subprocess.CalledProcessError, ValueError):
                pass
            if event == "pull_request" and paths is not None:
                try:
                    digest = own_diff(start, head)
                except subprocess.CalledProcessError:
                    pass  # No hash: this run records none and carries none.
    proposed = paths is None or bool(paths - METADATA)
    active = mode == "qualified" and candidate
    # No metadata-only narrowing until a trusted repository variable opts in.
    selected = proposed or not active
    flags = dict.fromkeys(SUITES, selected)
    # Separate and on by default: backend_to_queue is a pull request into dev,
    # without the ci:full label or the BACKEND_FULL_ON_PULL_REQUESTS=on switch.
    # Its merge group runs the full backend suite, so the pull request skips
    # it when nothing it changed is backend input. Unknown impact runs it.
    backend_left = (
        backend_to_queue
        and event == "pull_request"
        and paths is not None
        and backend_untouched(paths)
    )
    if backend_left:
        flags["backend"] = flags["metrics"] = False
    # The same pull request, backend changed but no Metrics input: only the
    # Metrics legs move. A rollup (head branch ROLLUP_PREFIX) keeps them, so
    # every member meets them before the queue.
    metrics_left = (
        backend_to_queue
        and event == "pull_request"
        and paths is not None
        and not rollup
        and not backend_left
        and not any(matches(METRICS_INPUTS, path) for path in paths)
    )
    if metrics_left:
        flags["metrics"] = False
    # main() hands a receipt only to a pull request into dev from this
    # repository: not a fork, not a rollup, no ci:full. A migration keeps the
    # run: a dev merge can add a second latest migration to the same app,
    # which only the plan job checks.
    carried = None
    if (
        previous is not None
        and backend_to_queue
        and event == "pull_request"
        and flags["backend"]
        and digest is not None
        and not any(b"/migrations/" in path for path in paths)
    ):
        try:
            carried = carry_source(previous, base, head, digest, flags["metrics"])
        except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
            carried = None
    if carried is not None:
        flags["backend"] = flags["metrics"] = False
    tooling, built = (
        (True, True)
        if paths is None
        else rehearsal_inputs(paths, update_safety_declared(tested))
    )
    # Group member labels are not available here. A group may carry a forced
    # Standalone proof even for metadata-only changes.
    flags["any"] |= event == "merge_group" or standalone
    if event == "pull_request" and paths is not None:
        # Only what the ordinary jobs read (UPDATE_CI_PR_PATHS), within the
        # workflow's own pull_request path filter; unknown impact runs.
        flags["ordinary_update"] = flags["ordinary_update"] and update_ci_relevant(
            paths
        )
    landed_paths = None
    if group_scope and event == "merge_group" and paths is not None:
        # Off unless the trusted repository variable MERGE_GROUP_SCOPE is
        # exactly "on". Update CI is not a required check. A group runs its
        # ordinary jobs only when what it lands (every entry ahead included)
        # touches the pull request list or a CI definition; unknown impact
        # runs them.
        landed_paths = landed_changes(landed, head)
        if landed_paths is not None and not update_ci_group_relevant(
            paths | landed_paths
        ):
            flags["ordinary_update"] = False
    def touches(patterns):
        return any(
            glob_match(pattern, path.decode("utf-8", "surrogateescape"))
            for path in paths
            for pattern in patterns
        )

    error_feed = paths is None or touches(ERROR_FEED_PATHS)
    # error_feed_to_rollup: main() says this is an ordinary pull request into
    # dev (this repository, not a rollup, no ci:full). It runs the legs only
    # for ERROR_FEED_PR_PATHS; its rollup and merge group run them in full.
    error_feed_left = (
        error_feed_to_rollup
        and event == "pull_request"
        and paths is not None
        and error_feed
        and not touches(ERROR_FEED_PR_PATHS)
    )
    flags.update(
        error_feed_needed=error_feed and not error_feed_left,
        update_safety=paths is None or bool(paths),
        executor_base=candidate and (paths is None or bool(paths & PIN_INPUTS)),
        tooling=tooling,
        built=built,
        python=True,
    )
    if force_full:
        # A caller asked for the full suite (the release gate, release-images
        # backend_tests): no narrowing of any kind applies, whatever the event.
        for key in SUITES:
            flags[key] = True
        flags.update(
            error_feed_needed=True,
            update_safety=True,
            ordinary_update=True,
            tooling=True,
            built=True,
        )
        backend_left = metrics_left = error_feed_left = False
        carried = None
    # The pin check is a pre-merge invariant, not a suite: already-released
    # pins are expected to exist. Do not demand an unpublished pin on all PRs.
    return {
        "version": VERSION,
        "event": event,
        "policy_base": base,
        "diff_base": start,
        "diff_head": head,
        "tested_commit": tested,
        "tested_tree": tree,
        "path_count": None if paths is None else len(paths),
        # The merge group's landed base when its diff was read, else None.
        "update_diff_base": None if landed_paths is None else landed,
        "policy_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "mode": "qualified" if active and not force_full else "full",
        "forced_full": force_full,
        "proposed": proposed,
        "forced_standalone": standalone or event == "merge_group",
        "backend_left_to_queue": backend_left,
        "metrics_left_to_queue": metrics_left,
        # The pull request's own patch, for the receipt; None when unknown.
        "own_diff_sha256": digest,
        # The run whose green backend verdict this push keeps, else None.
        "backend_carried_from": carried,
        "error_feed_left_to_rollup": error_feed_left,
        "flags": flags,
        "reason": (
            "forced full scope"
            if force_full
            else "full control"
            if not candidate
            else "impact unknown"
            if paths is None
            else "shared or unqualified input"
            if proposed
            else "only certified metadata or empty diff"
        ),
    }


def merge_queue_only_e2e(flags, event, base_ref, opt_in, standalone):
    """Leave E2E to the merge queue on a pull request into dev.

    Every merge group runs E2E (flags["any"] is forced on for merge_group), and
    a pull request into dev can only land through the queue, so the pull
    request's own run would repeat it. The repository variable
    E2E_ON_PULL_REQUESTS=on, or the e2e-standalone label, keeps it on the pull
    request. Other bases (main, release and stacked branches) are unchanged.
    """
    if (
        event == "pull_request"
        and base_ref == "dev"
        and opt_in != "on"
        and not standalone
    ):
        flags["any"] = False
        return True
    return False


def carry_candidate(env, backend_to_queue):
    """The previous head's green receipt when this push may keep it, else None.

    Only Backend CI's own run for a push to a pull request from this
    repository into dev, not a rollup, without ci:full and with neither
    switch set (BACKEND_FULL_ON_PULL_REQUESTS=on, BACKEND_CARRY=off). Only
    a push (synchronize) payload names the previous head in BEFORE_SHA. It
    reads nothing in any other case. A failed read runs the suite.
    """
    before = env.get("BEFORE_SHA", "")
    if not (
        backend_to_queue
        and env.get("GITHUB_EVENT_NAME") == "pull_request"
        and env.get("GITHUB_WORKFLOW") == "Backend CI"
        and env.get("GITHUB_REPOSITORY")
        and env.get("PR_HEAD_REPO") == env["GITHUB_REPOSITORY"]
        and not env.get("GITHUB_HEAD_REF", ROLLUP_PREFIX).startswith(ROLLUP_PREFIX)
        and env.get("BACKEND_CARRY") != "off"
        and re.fullmatch(r"[1-9][0-9]*", env.get("PR_NUMBER", ""))
        and re.fullmatch(r"[0-9a-f]{40}", before)
        and before != "0" * 40
    ):
        return None
    try:
        found = previous_receipt(gh_api, env["GITHUB_REPOSITORY"], before)
    except Exception as exc:  # noqa: BLE001 - an unread receipt runs the suite
        sys.stderr.write(f"Backend carry: no receipt read ({type(exc).__name__})\n")
        return None
    return found and {**found, "pr": int(env["PR_NUMBER"])}


def error_feed_to_rollup(env):
    """Whether this is an ordinary pull request into dev for the Error Feed legs.

    E2E CI's own run of a pull request from this repository, not a rollup
    branch (the train's prefix, as in devflow_approval.py), whose live labels
    were read and carry no ci:full. A fork, a rollup, ci:full, a failed label
    read, another base or event, or another caller keeps today's list. Only
    E2E CI reads error_feed_needed, and it sets ERROR_FEED_FULL_LABEL, not
    CI_FULL_LABEL, so its backend flags keep their plan.
    """
    return (
        env.get("GITHUB_EVENT_NAME") == "pull_request"
        and env.get("GITHUB_WORKFLOW") == "E2E CI"
        and env.get("GITHUB_BASE_REF") == "dev"
        and env.get("ERROR_FEED_FULL_LABEL") == "false"
        and bool(env.get("GITHUB_REPOSITORY"))
        and env.get("PR_HEAD_REPO") == env.get("GITHUB_REPOSITORY")
        and not env.get("GITHUB_HEAD_REF", ROLLUP_PREFIX).startswith(ROLLUP_PREFIX)
    )


def forced_scope(env):
    """Whether the caller forced the full suite (CI_FORCE_SCOPE=full).

    Empty means no request. Any other value is an error, never a narrower
    plan: a typo in the release gate must not quietly test less.
    """
    value = env.get("CI_FORCE_SCOPE", "")
    if value not in ("", "full"):
        raise ValueError(f"CI_FORCE_SCOPE must be empty or 'full', not {value!r}")
    return value == "full"


def main():
    force_full = forced_scope(os.environ)
    # Only Backend CI (alone or called by Retarget proof) reads the ci:full
    # label and says "false"; any other caller, or a failed label read,
    # keeps the backend suite.
    backend_to_queue = (
        os.environ.get("GITHUB_BASE_REF") == "dev"
        and os.environ.get("CI_FULL_LABEL") == "false"
        and os.environ.get("BACKEND_FULL_ON_PULL_REQUESTS") != "on"
    )
    p = plan(
        os.environ["GITHUB_EVENT_NAME"],
        os.environ["GITHUB_SHA"],
        os.environ["BASE_SHA"],
        os.environ["HEAD_SHA"],
        os.environ.get("CI_SCOPE_MODE", ""),
        os.environ.get("STANDALONE_LABEL") == "true",
        os.environ.get("LANDED_BASE_SHA", ""),
        group_scope=os.environ.get("MERGE_GROUP_SCOPE") == "on",
        backend_to_queue=backend_to_queue,
        rollup=os.environ.get("GITHUB_HEAD_REF", "").startswith(ROLLUP_PREFIX),
        previous=carry_candidate(os.environ, backend_to_queue),
        error_feed_to_rollup=error_feed_to_rollup(os.environ),
        force_full=force_full,
    )
    if p.get("error_feed_left_to_rollup"):
        print(
            "::notice title=Error Feed E2E::Not run on this pull request: it changes"
            " only code the Error Feed legs share with other features. Its rollup and"
            " the merge queue run them. To run them here, add the ci:full label"
            " and re-run all E2E CI jobs, or push a commit."
        )
    p["e2e_in_merge_queue_only"] = not force_full and merge_queue_only_e2e(
        p["flags"],
        os.environ["GITHUB_EVENT_NAME"],
        os.environ.get("GITHUB_BASE_REF", ""),
        os.environ.get("E2E_ON_PULL_REQUESTS", ""),
        os.environ.get("STANDALONE_LABEL") == "true",
    )
    print(json.dumps(p, sort_keys=True))
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        print("scope=" + json.dumps(p, separators=(",", ":")), file=f)
        for key, value in p["flags"].items():
            print(f"{key}={str(value).lower()}", file=f)


if __name__ == "__main__":
    main()
