import { resolveBackendContainer, runEnvironmentScript, seedSuffix } from './simulate-seed';

/**
 * Seeds a built, versioned Simulate environment in the caller's org and workspace.
 *
 * The product makes an environment only through a builder build, which needs the
 * simulation runner and a sandbox; this harness starts neither. So, as
 * `lib/simulate-seed.ts` does for call logs, this runs the platform's own services
 * inside the selected stack's backend container, in the order a build reaches them:
 * `create_hosted_job` (the job row; it dispatches nothing), `register_attempt` and
 * `provision_scenarios` (the scenario index), then `record_authoring` on a minimal
 * authoring archive packed by `archives.pack_archive`, which writes the environment
 * and suite versions and their bundles to object storage and makes them the default
 * pair. Stage outputs pinned to that pair let the environment page open as built.
 * The sequence is the one `simulate/tests/test_harness_versioning_rollback.py::_built`
 * uses; a change to those services breaks this seeder loudly, at the call.
 *
 * With `agentVersion`, the environment also saves a version of its agent, which Epoch needs to
 * change it: one active `AgentVersion` of the agent its test runs (as
 * `lib/harness_environment_seed.py` makes one), pinned as the environment's by the versioning
 * backfill (`backfill_environment`), as a build pins it. A real save of a version queues a
 * preflight in a sandbox, which this stack does not start.
 *
 * Needs HARNESS_VERSIONING_ENABLED on the stack (both e2e overlays set it).
 */
export interface EnvironmentSeed {
  environmentId: string;
  name: string;
  scenarioNames: string[];
  scenarioKeys: string[];
  /** The default environment version: the newest one. */
  environmentVersionId: string;
  /** Every environment version, oldest first. */
  environmentVersionIds: string[];
  suiteVersionId: string;
  /** The code agent that owns the environment, when seeded with `owner`; else null. */
  owner: { agentDefinitionId: string; name: string } | null;
  /** With `agentVersion`: the agent version Epoch changes. */
  agentVersionId: string | null;
}

const SEED_SCRIPT = `
import json
import os
import sys
import traceback

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from minio.error import S3Error

from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import ensure_bucket, get_storage_client

# Parallel workers seed at once, and the platform creates the upload bucket on its first
# write by checking, then creating. Create it here first: a racing create's
# BucketAlreadyOwnedByYou means another worker made it, which is success.
try:
    ensure_bucket(get_storage_client(), UPLOAD_BUCKET_NAME)
except S3Error as exc:
    if exc.code != "BucketAlreadyOwnedByYou":
        raise

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import HostedHarnessJob, HostedHarnessStageOutput
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import (
    create_hosted_job,
    pinned_stage_outputs,
    provision_scenarios,
    register_attempt,
)

SCENARIOS = ("order_status_lookup", "refund_request")


def key(name):
    return name.replace("_", "-")


def payload(organization, workspace, suffix):
    from fixture_github_source import fixture_github_source

    source = fixture_github_source(
        organization, workspace, suffix,
        refuse_at_launch=os.environ.get("SEED_REFUSE_SOURCE_AT_LAUNCH") == "1",
    )
    refs = {
        name: {"key": f"harness-{name.lower()}", "manager": "platform-vault",
               "purpose": "target_provider", "version": "1"}
        for name in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    }
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": source,
        "agent": {"connector": "auto", "config": {}, "secret_refs": refs},
        "scenario_count": len(SCENARIOS),
        "seed": 42,
        "runtime": {"isolation": "dedicated_vm", "cpu_units": 4, "memory_mb": 8192, "parallelism": 1,
                    "concurrency_weight": 1, "max_duration_seconds": 600, "network_policy": "live"},
        "security": {"untrusted_source": True, "read_only_source": True, "allow_privileged": False,
                     "allow_host_runtime_control": False, "allowed_egress_domains": ["api.example.com"]},
        "retry": {"max_infrastructure_attempts": 2, "initial_backoff_seconds": 1, "max_backoff_seconds": 15,
                  "retryable_domains": ["infrastructure"]},
        "artifacts": {"level": "full", "retention_days": 30, "allow_bundle_download": False,
                      "max_artifact_bytes": 1024},
        "metadata": {},
    }


def authoring(rules):
    documents = [
        {"name": n, "scenario_key": key(n), "instruction": f"call about {n}", "tests": "t"}
        for n in SCENARIOS
    ]
    files = {
        "contract.json": json.dumps({"agent": "support", "tools": [], **({"hard_constraints": rules} if rules else {})}),
        "sub_goals.json": json.dumps(
            {"sub_goals": [{"name": "looks_up_order", "what": "looks up the order before answering"}]}
        ),
        "schema.sql": "create table orders(id int);",
        "handlers/lookup.py": "def handle(db):\\n    return {}\\n",
        "scenarios.json": json.dumps(documents),
        "environment-bundle/manifest.json": json.dumps({"files": []}),
        "runtime-validation.json": json.dumps({"status": "passed"}),
    }
    for document in documents:
        folder = f"scenarios/{document['name']}"
        files[f"{folder}/scenario.json"] = json.dumps(document)
        files[f"{folder}/ready.py"] = "def ready(world):\\n    return True\\n"
    return archives.pack_archive({path: text.encode() for path, text in files.items()})


def own(environment, organization, workspace, suffix):
    # With SEED_OWNER_PROJECT_ID, a code agent linked to that Observe project owns the
    # environment: its stored setup says "source", and the environment's test is its
    # (simulate/selectors/agent_environments.py::owned_by reads run_test.agent_definition).
    project_id = os.environ.get("SEED_OWNER_PROJECT_ID")
    if not project_id:
        return None
    from simulate.models import AgentDefinition, AgentVersion, RunTest
    from simulate.models.agent_setup import AgentVersionSetup
    from tracer.models.project import Project

    project = Project.no_workspace_objects.get(id=project_id, organization=organization)
    agent = AgentDefinition.objects.create(
        agent_name=f"e2e-env-owner-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="e2e seed: the code agent that owns a seeded environment",
        organization=organization,
        workspace=workspace,
        languages=["en"],
        production_project=project,
    )
    version = AgentVersion.objects.create(
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        description=f"e2e seed owner version {suffix}",
        commit_message="e2e seed owner",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    AgentVersionSetup.all_objects.create(
        agent_version=version, status=AgentVersionSetup.Status.STORED,
        agent_kind="source", agent_type="chat", name=agent.agent_name,
    )
    run_test = RunTest.objects.create(
        name=f"e2e-env-owner-run-{suffix}", agent_definition=agent,
        organization=organization, workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(run_test=run_test)
    return {"agentDefinitionId": str(agent.id), "name": agent.agent_name}


def main():
    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    name = os.environ["SEED_NAME"]

    stopped = os.environ.get("SEED_STOPPED_BUILD_ID")
    if stopped:
        # A build a person asked for, which stopped because the stack starts no sandbox. Queued
        # again as Retry leaves it (services/harness_build_retry.py _queue_and_start), without
        # the workflow: one that still runs could change what is written here.
        queued = HostedHarnessJob.no_workspace_objects.filter(
            id=stopped, organization=organization, workspace=workspace, state=HostedHarnessJob.State.FAILED,
        ).update(state=HostedHarnessJob.State.QUEUED, current_stage="queued", failure=None, terminal_at=None)
        if not queued:
            raise SystemExit(f"environment seed: {stopped} is no stopped build of this workspace")
        environment = HostedHarnessJob.no_workspace_objects.get(id=stopped)
        name = environment.name
    else:
        environment, _ = create_hosted_job(
            organization, payload(organization, workspace, suffix),
            idempotency_key=f"e2e-environment-seed-{suffix}", workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(name=name)
    attempt = register_attempt(environment.id, endpoint_base_url="https://e2e-seed.invalid").attempt
    provision_scenarios(attempt, {
        "operation": "provision",
        "name": "Suite",
        "agent_name": os.environ.get("SEED_AGENT_NAME"),
        "modality": os.environ["SEED_MODALITY"],
        "personas": [
            {"scenario_key": key(n), "name": n, "role": "customer", "situation": "s", "outcome": "o",
             "persona": {"name": n}}
            for n in SCENARIOS
        ],
    })
    environment.refresh_from_db()
    data = dict(environment.payload)
    data["metadata"] = {**(data.get("metadata") or {}),
                        "authoring_object_key": (
                            f"harness-authoring/{environment.organization_id}/{environment.id}/"
                            f"e2e-seed-{suffix}.tar.gz"
                        )}
    environment.payload = data
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    # A later version is a rebuild whose contract holds one more rule; the suite stays as it is.
    environment_versions = []
    for count in range(int(os.environ["SEED_ENVIRONMENT_VERSIONS"])):
        rules = [f"rule added in v{number}" for number in range(2, count + 2)]
        record_authoring(environment, authoring(rules), origin="authoring")
        environment.refresh_from_db()
        if environment.environment_version_id is None or environment.suite_version_id is None:
            raise SystemExit("environment seed: record_authoring made no versions; is HARNESS_VERSIONING_ENABLED on?")
        environment_versions.append(str(environment.environment_version_id))

    agent_version_id = None
    if os.environ.get("SEED_AGENT_VERSION") == "1":
        from simulate.models import AgentVersion, RunTest
        from simulate.services.harness_versioning.backfill import backfill_environment

        definition_id = RunTest.objects.get(id=environment.run_test_id).agent_definition_id
        AgentVersion.no_workspace_objects.create(
            agent_definition_id=definition_id, organization=organization, workspace=workspace,
            description="e2e environment seed", commit_message="e2e environment seed",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        backfill_environment(environment.id)
        environment.refresh_from_db()
        if environment.agent_version_id is None:
            raise SystemExit("environment seed: the backfill pinned no agent version")
        agent_version_id = str(environment.agent_version_id)

    pinned = pinned_stage_outputs(environment.environment_version, environment.suite_version)
    for output in [*pinned.values(), {"kind": "environment", "title": "Execution environment", "data": {"a": 1}}]:
        HostedHarnessStageOutput.no_workspace_objects.create(
            job=environment, kind=output["kind"], title=output["title"],
            summary=output.get("summary") or "", data=output["data"],
        )
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(stage_outputs=list(pinned.values()))

    owner = own(environment, organization, workspace, suffix)

    print(json.dumps({
        "owner": owner,
        "environmentId": str(environment.id),
        "name": name,
        "scenarioNames": list(SCENARIOS),
        "scenarioKeys": [key(n) for n in SCENARIOS],
        "environmentVersionId": str(environment.environment_version_id),
        "environmentVersionIds": environment_versions,
        "suiteVersionId": str(environment.suite_version_id),
        "agentVersionId": agent_version_id,
    }))


# Exit at once after the result is out, never through interpreter shutdown, as
# e2e/lib/evidence_epoch_seed.py does: Django setup leaves gRPC's native threads
# running, and one of them calling into Python while the interpreter finalizes can
# abort the process after the result was printed. Every write above is committed
# already. stdout is a pipe under docker exec: flush before os._exit, which skips it.
try:
    main()
except BaseException:  # noqa: BLE001 - reported, then a failing exit status
    traceback.print_exc()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(1)
sys.stdout.flush()
sys.stderr.flush()
os._exit(0)
`;

export function seedEnvironment(opts: {
  organizationId: string;
  workspaceId: string;
  name: string;
  agentName?: string;
  /** How many environment versions; each after the first adds the rule "rule added in v<n>". */
  environmentVersions?: number;
  /**
   * A code agent linked to this Observe project owns the environment, so Observe's
   * "Create environment test" and the drawer's "From production" find it.
   */
  owner?: { projectId: string };
  /** Also save a version of the environment's agent, which Epoch changes. */
  agentVersion?: boolean;
  /**
   * Seed a source ref the run launch refuses (github_ref_invalid, stage acquiring_source)
   * before any fetch, so a run a simulation runner launches fails at once and with no
   * network. Otherwise the launch reads the pinned commit from workspace storage.
   */
  refuseSourceAtLaunch?: boolean;
}): EnvironmentSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  return runEnvironmentScript(container, SEED_SCRIPT, `env-seed-${suffix}.pyz`, {
    SEED_ORG_ID: opts.organizationId,
    SEED_WORKSPACE_ID: opts.workspaceId,
    SEED_SUFFIX: suffix,
    SEED_NAME: opts.name,
    SEED_AGENT_NAME: opts.agentName ?? '',
    SEED_ENVIRONMENT_VERSIONS: String(opts.environmentVersions ?? 1),
    SEED_OWNER_PROJECT_ID: opts.owner?.projectId ?? '',
    SEED_AGENT_VERSION: opts.agentVersion ? '1' : '0',
    SEED_REFUSE_SOURCE_AT_LAUNCH: opts.refuseSourceAtLaunch ? '1' : '0',
    SEED_MODALITY: 'voice',
  }) as EnvironmentSeed;
}

/**
 * Stands in for the builder of a build the page asked for: what `seedEnvironment` leaves of a finished
 * build, on that job, so its agent, its name and what it was asked to test are the person's own. The
 * stack starts no sandbox, so a real build stops at once (`sandbox_launch_failed`); only one that has
 * stopped is taken, as its launch could change it until then.
 */
export function finishStoppedBuild(opts: {
  organizationId: string;
  workspaceId: string;
  environmentId: string;
}): EnvironmentSeed {
  const suffix = seedSuffix();
  return runEnvironmentScript(resolveBackendContainer(), SEED_SCRIPT, `env-build-${suffix}.pyz`, {
    SEED_ORG_ID: opts.organizationId,
    SEED_WORKSPACE_ID: opts.workspaceId,
    SEED_SUFFIX: suffix,
    SEED_NAME: '',
    SEED_ENVIRONMENT_VERSIONS: '1',
    SEED_MODALITY: 'chat',
    SEED_STOPPED_BUILD_ID: opts.environmentId,
  }) as EnvironmentSeed;
}
