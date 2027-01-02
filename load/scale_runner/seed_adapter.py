#!/usr/bin/env python3
"""Thin synthetic multi-org seed and MinIO fixture adapter for scale runs.

Executed inside the ``backend`` container via ``docker exec`` so
``load/locustfiles/`` remains completely free of Django and ORM imports.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import pathlib
import sys
import tarfile
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

SCALE_EMAIL_DOMAIN = "scale.futureagi.invalid"
SCALE_RL_ENV_NAME = "scale_rl_env"
SCALE_RL_SUITE_NAME = "scale_v1"
SCALE_RL_DEPLOYMENT = f"{SCALE_RL_ENV_NAME}@{SCALE_RL_SUITE_NAME}"
SCALE_RL_TASKS = tuple(f"scale-task-{i:02d}" for i in range(1, 17))
SCALE_DATASET_ROWS = 12
SCALE_J4_CONNECTED_CALLS = 16
SCALE_J4_FAILED_CALLS = 2

JOURNEY_DEFAULT_ORGS: dict[str, int] = {
    "j1": 25,
    "j2": 20,
    "j3": 25,
    "j4": 11,
    "j5": 50,
    "j6": 30,
    "j7": 25,
    "smoke": 10,
}


def synthetic_org_email(org_index: int, seed: int) -> str:
    # Prefix matches tfc.settings.e2e licensed-org check so J4 error_feed works without EE_LICENSE_KEY.
    return f"e2e-licensed-scale-{seed}-{org_index:03d}@{SCALE_EMAIL_DOMAIN}"


def source_object_key(
    organization_id: str | uuid.UUID, source_id: str | uuid.UUID
) -> str:
    """Return the exact MinIO object key read by HostedSourceAcquirer for archive sources."""
    return f"harness-sources/{organization_id}/{source_id}.tar.gz"


def deterministic_source_archive_bytes(org_index: int, seed: int) -> bytes:
    """Create a deterministic ``source/``-rooted ``.tar.gz`` agent bundle in memory."""
    main_py = (
        f"# Synthetic scale harness fixture org={org_index} seed={seed}\n"
        "def respond(message: str) -> str:\n"
        "    return f'echo: {message}'\n"
    ).encode()
    reqs_txt = b"# Deterministic empty dependency manifest for scale harness.\n"

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tar:
        for name, content in (
            ("source/main.py", main_py),
            ("source/requirements.txt", reqs_txt),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mode = 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tar.addfile(info, io.BytesIO(content))

    gz_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz_buf, mtime=0) as gz:
        gz.write(tar_buf.getvalue())
    return gz_buf.getvalue()


def build_browser_storage_state(
    frontend_origin: str, org: Mapping[str, Any]
) -> dict[str, Any]:
    """Build a Playwright ``storageState`` JSON object for pre-authenticated browser probes."""
    origin = frontend_origin.rstrip("/")
    return {
        "cookies": [],
        "origins": [
            {
                "origin": origin,
                "localStorage": [
                    {
                        "name": "accessToken",
                        "value": str(org.get("access_token") or ""),
                    },
                    {
                        "name": "refreshToken",
                        "value": str(org.get("refresh_token") or ""),
                    },
                    {"name": "rememberMe", "value": "true"},
                ],
            }
        ],
    }


def build_seed_manifest(
    journey: str, seed: int, orgs: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    return {
        "schema": "scale-seed-manifest/1",
        "journey": journey,
        "seed": int(seed),
        "org_ids": [str(o["organization_id"]) for o in orgs],
        "orgs": [dict(o) for o in orgs],
    }


def write_json_atomic(path: pathlib.Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    tmp.replace(path)


def _require_scale_stack_env() -> None:
    if os.environ.get("FUTURE_AGI_SCALE_STACK", "").strip() != "1":
        raise RuntimeError(
            "refusing to seed or reset outside the scale stack "
            "(FUTURE_AGI_SCALE_STACK must be '1')"
        )


def _resolve_django_backend_dir(
    script_path: pathlib.Path | None = None,
    container_backend: pathlib.Path = pathlib.Path("/app/backend"),
) -> str | None:
    if container_backend.is_dir():
        return str(container_backend)
    parents = (script_path or pathlib.Path(__file__)).resolve().parents
    if len(parents) > 2:
        repo_backend = parents[2] / "futureagi"
        if repo_backend.is_dir():
            return str(repo_backend)
    return None


def _bootstrap_django() -> None:
    backend_dir = _resolve_django_backend_dir()
    if backend_dir and backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.e2e")
    import django

    django.setup()


def reset_synthetic_orgs() -> int:
    """Remove synthetic scale organizations from prior runs and clear Django caches."""
    _require_scale_stack_env()
    from accounts.models import Organization, User
    from django.core.cache import cache
    from tfc.middleware.workspace_context import set_workspace_context

    set_workspace_context(workspace=None, organization=None)
    org_ids = list(
        User.objects.filter(email__endswith=f"@{SCALE_EMAIL_DOMAIN}")
        .exclude(organization_id__isnull=True)
        .values_list("organization_id", flat=True)
        .distinct()
    )
    removed = len(org_ids)
    if org_ids:
        Organization.objects.filter(id__in=org_ids).delete()
    User.objects.filter(email__endswith=f"@{SCALE_EMAIL_DOMAIN}").delete()
    try:
        cache.clear()
    except Exception as exc:  # noqa: BLE001 - cache clear is best-effort on reset
        print(f"seed_adapter warning: cache clear failed: {exc}", file=sys.stderr)
    return removed


def _upload_harness_source(
    organization_id: uuid.UUID, source_id: uuid.UUID, archive_bytes: bytes
) -> str:
    from simulate.services.hosted_harness_gateway import (
        get_storage_client,
        put_private_object,
    )

    key = source_object_key(organization_id, source_id)
    digest = hashlib.sha256(archive_bytes).hexdigest()
    put_private_object(
        key,
        io.BytesIO(archive_bytes),
        len(archive_bytes),
        content_type="application/gzip",
        metadata={
            "folder-name": "scale-agent",
            "source-fingerprint": f"sha256:{digest}",
        },
        client=get_storage_client(),
    )
    return key


def _build_rl_release_archive(kind: str, manifest: Mapping[str, Any]) -> bytes:
    """Create a deterministic minimal tar.gz archive for a synthetic RL release."""
    buf = io.BytesIO()
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        info = tarfile.TarInfo(name=f"{kind}.json")
        info.size = len(manifest_bytes)
        info.mtime = 0
        tar.addfile(info, io.BytesIO(manifest_bytes))
    return buf.getvalue()


def _upload_rl_release_archive(object_key: str, archive_bytes: bytes) -> str:
    """Upload a synthetic RL release archive into private storage under harness-releases/."""
    from tfc.utils.private_storage import put_private_object
    from tfc.utils.storage_client import get_storage_client

    put_private_object(
        object_key,
        io.BytesIO(archive_bytes),
        len(archive_bytes),
        content_type="application/gzip",
        client=get_storage_client(),
    )
    return object_key


def _ensure_ready_rl_release() -> tuple[str, str]:
    """Seed a shared ready RL release (DB rows + MinIO archives) for J7 ORS sessions."""
    from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease
    from simulate.services.harness_versioning.locked_versions import (
        MIN_TEST_TASKS,
        TaskSplit,
    )
    from simulate.services.rl_sessions import release_roster
    from tfc.middleware.workspace_context import set_workspace_context

    set_workspace_context(workspace=None, organization=None)

    env_manifest = {
        "name": SCALE_RL_ENV_NAME,
        "schema_version": "futureagi.environment-release.v1",
    }
    env_archive = _build_rl_release_archive("environment", env_manifest)
    env_hex = hashlib.sha256(env_archive).hexdigest()
    env_digest = f"sha256:{env_hex}"
    env_object_key = f"harness-releases/system/environment/{env_hex}.tar.gz"
    _upload_rl_release_archive(env_object_key, env_archive)

    env_rel, _ = HarnessEnvironmentRelease.no_workspace_objects.update_or_create(
        organization=None,
        name=SCALE_RL_ENV_NAME,
        defaults={
            "digest": env_digest,
            "object_key": env_object_key,
            "manifest": env_manifest,
            "deleted": False,
        },
    )
    scenarios = [{"key": key} for key in SCALE_RL_TASKS]
    initial_suite_manifest = {
        "name": SCALE_RL_SUITE_NAME,
        "schema_version": "futureagi.suite-release.v1",
        "scenarios": scenarios,
    }
    suite_archive = _build_rl_release_archive("suite", initial_suite_manifest)
    suite_hex = hashlib.sha256(suite_archive).hexdigest()
    suite_digest = f"sha256:{suite_hex}"
    suite_object_key = f"harness-releases/system/suite/{suite_hex}.tar.gz"
    _upload_rl_release_archive(suite_object_key, suite_archive)

    suite_rel, _ = HarnessSuiteRelease.no_workspace_objects.update_or_create(
        organization=None,
        environment=env_rel,
        name=SCALE_RL_SUITE_NAME,
        defaults={
            "digest": suite_digest,
            "object_key": suite_object_key,
            "manifest": initial_suite_manifest,
            "splits": {},
            "deleted": False,
        },
    )
    roster = release_roster(suite_rel)
    train_tasks = [k for k, split in roster.items() if split == TaskSplit.TRAIN]
    test_tasks = [k for k, split in roster.items() if split == TaskSplit.TEST]
    if len(test_tasks) < MIN_TEST_TASKS or not train_tasks:
        raise RuntimeError(
            f"seeded RL release split invalid: train={len(train_tasks)}, "
            f"test={len(test_tasks)} (need >=1 train and >={MIN_TEST_TASKS} test)"
        )
    suite_rel.splits = dict(roster)
    suite_rel.manifest = {
        "name": SCALE_RL_SUITE_NAME,
        "schema_version": "futureagi.suite-release.v1",
        "scenarios": [{"key": k, "split": split} for k, split in roster.items()],
    }
    suite_rel.save(update_fields=["splits", "manifest"])
    return SCALE_RL_DEPLOYMENT, train_tasks[0]


def _seed_one_org(
    *,
    journey: str,
    org_index: int,
    seed: int,
    rl_deployment: str | None,
    rl_task_handle: str | None = None,
) -> dict[str, Any]:
    from accounts.models import User, Workspace
    from accounts.utils import first_signup
    from tfc.middleware.workspace_context import set_workspace_context

    email = synthetic_org_email(org_index, seed)
    # Deterministic per-org local password used only inside ephemeral scale containers.
    local_pass = f"ScalePass-{seed}-{org_index:03d}!"
    first_signup(
        {
            "email": email,
            "full_name": f"Scale Org {org_index}",
            "password": local_pass,
        },
        seed_demo_data=False,
    )
    user = User.objects.select_related("organization").get(email=email)
    org = user.organization
    workspace = (
        Workspace.objects.filter(organization=org).order_by("created_at").first()
    )
    if workspace is None:
        workspace = Workspace.objects.create(name="Default", organization=org)
    set_workspace_context(workspace=workspace, organization=org)
    try:
        return _seed_one_org_in_workspace(
            journey=journey,
            org_index=org_index,
            seed=seed,
            rl_deployment=rl_deployment,
            rl_task_handle=rl_task_handle,
            user=user,
            org=org,
            workspace=workspace,
            email=email,
        )
    finally:
        set_workspace_context(workspace=None, organization=None)


def _seed_one_org_in_workspace(
    *,
    journey: str,
    org_index: int,
    seed: int,
    rl_deployment: str | None,
    rl_task_handle: str | None,
    user: Any,
    org: Any,
    workspace: Any,
    email: str,
) -> dict[str, Any]:
    from accounts.models import OrgApiKey
    from accounts.services.token_service import issue_tokens
    from django.utils import timezone
    from model_hub.models.ai_model import AIModel
    from model_hub.models.choices import (
        CellStatus,
        DatasetSourceChoices,
        DataTypeChoices,
        ModelTypes,
        SourceChoices,
        StatusType,
    )
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from simulate.models import (
        AgentDefinition,
        CallExecution,
        RunTest,
        Scenarios,
        SimulatorAgent,
        TestExecution,
    )
    from tracer.models.project import Project
    from tracer.models.trace_scan import TraceScanConfig

    tokens = issue_tokens(user, accept_invites=False)
    access_token = tokens["access"] if isinstance(tokens, dict) else tokens[0]
    refresh_token = tokens["refresh"] if isinstance(tokens, dict) else tokens[1]

    api_key_val = f"fi_scale_{uuid.uuid4().hex[:24]}"
    secret_key_val = f"fi_sec_{uuid.uuid4().hex}"
    OrgApiKey.objects.create(
        name=f"scale-key-{org_index}",
        api_key=api_key_val,
        secret_key=secret_key_val,
        organization=org,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
    )

    project_name = f"scale-project-{seed}-{org_index:03d}"
    project = Project.objects.create(
        name=project_name,
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"scale_seed": seed},
        session_config=[],
    )
    if journey == "j4":
        TraceScanConfig.no_workspace_objects.update_or_create(
            project=project,
            defaults={
                "sampling_rate": 1.0,
                "enabled": True,
                "scan_version": "omega-v1",
                "omega_memory": [
                    {"id": "scale-rule", "text": "Detect synthetic scale tool errors."}
                ],
                "omega_limits": {"max_model_calls": 2},
            },
        )

    source_id = uuid.uuid4()
    if journey in ("j1", "smoke"):
        _upload_harness_source(
            org.id, source_id, deterministic_source_archive_bytes(org_index, seed)
        )

    agent_def = AgentDefinition.objects.create(
        agent_name=f"scale-agent-{org_index}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Synthetic scale test chat agent",
        organization=org,
        workspace=workspace,
        languages=["en"],
    )
    sim_agent = SimulatorAgent.objects.create(
        name=f"scale-sim-{org_index}",
        prompt="Synthetic scale test user simulator",
        organization=org,
        workspace=workspace,
    )

    dataset = Dataset.objects.create(
        name=f"scale-dataset-{org_index}",
        organization=org,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
    )
    col = Column.objects.create(
        name="prompt",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        dataset=dataset,
        status=StatusType.COMPLETED.value,
    )
    for row_order in range(SCALE_DATASET_ROWS):
        row = Row.objects.create(dataset=dataset, order=row_order)
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=col,
            value=f"Synthetic scenario prompt {row_order}",
            status=CellStatus.PASS.value,
        )

    scenarios: list[Scenarios] = []
    scenario_count = 3 if journey == "j2" else 1
    for s_idx in range(scenario_count):
        scn = Scenarios.objects.create(
            name=f"scale-scenario-{org_index}-{s_idx}",
            source="scale",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
            organization=org,
            workspace=workspace,
            simulator_agent=sim_agent,
            agent_definition=agent_def,
            dataset=dataset,
            status=StatusType.COMPLETED.value,
        )
        scenarios.append(scn)

    run_test = RunTest.objects.create(
        name=f"scale-run-test-{org_index}",
        organization=org,
        workspace=workspace,
        agent_definition=agent_def,
        simulator_agent=sim_agent,
    )
    run_test.scenarios.set(scenarios)

    debug_exec_id = ""
    if journey == "j4":
        debug_exec = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            started_at=timezone.now(),
            completed_at=timezone.now(),
            total_scenarios=SCALE_J4_CONNECTED_CALLS,
            scenario_ids=[str(scenarios[0].id)],
            simulator_agent=sim_agent,
            agent_definition=agent_def,
            execution_metadata={"project_id": str(project.id)},
        )
        completed_calls = SCALE_J4_CONNECTED_CALLS - SCALE_J4_FAILED_CALLS
        for idx in range(SCALE_J4_CONNECTED_CALLS):
            call_status = (
                CallExecution.CallStatus.COMPLETED
                if idx < completed_calls
                else CallExecution.CallStatus.FAILED
            )
            CallExecution.objects.create(
                test_execution=debug_exec,
                scenario=scenarios[0],
                simulation_call_type=CallExecution.SimulationCallType.VOICE,
                status=call_status,
                duration_seconds=30,
            )
        debug_exec_id = str(debug_exec.id)

    role = "standard"
    if journey == "j4":
        role = "heavy" if org_index == 0 else "normal"

    return {
        "organization_id": str(org.id),
        "workspace_id": str(workspace.id),
        "project_id": str(project.id),
        "project_name": project_name,
        "user_email": email,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "api_key": api_key_val,
        "secret_key": secret_key_val,
        "gateway_api_key": os.getenv("AGENTCC_INTERNAL_API_KEY", ""),
        "harness_source_id": str(source_id),
        "agent_definition_id": str(agent_def.id),
        "scenario_dataset_id": str(dataset.id),
        "scenario_id": str(scenarios[0].id),
        "run_test_id": str(run_test.id),
        "debug_test_execution_id": debug_exec_id,
        "rl_env_name": rl_deployment or "",
        "rl_task_handle": rl_task_handle or SCALE_RL_TASKS[0],
        "role": role,
    }


def seed_all(
    *,
    journey: str,
    num_orgs: int,
    seed: int,
    manifest_out: pathlib.Path,
    storage_state_out: pathlib.Path | None,
    frontend_origin: str,
    reset_first: bool = True,
) -> dict[str, Any]:
    _require_scale_stack_env()
    _bootstrap_django()
    if reset_first:
        reset_synthetic_orgs()
    rl_deployment: str | None = None
    rl_task_handle: str | None = None
    if journey == "j7":
        rl_deployment, rl_task_handle = _ensure_ready_rl_release()
    orgs = [
        _seed_one_org(
            journey=journey,
            org_index=idx,
            seed=seed,
            rl_deployment=rl_deployment,
            rl_task_handle=rl_task_handle,
        )
        for idx in range(num_orgs)
    ]
    manifest = build_seed_manifest(journey, seed, orgs)
    write_json_atomic(manifest_out, manifest)
    if storage_state_out is not None and orgs:
        write_json_atomic(
            storage_state_out,
            build_browser_storage_state(frontend_origin, orgs[0]),
        )
    return manifest


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Seed synthetic orgs and MinIO fixtures for scale runs."
    )
    ap.add_argument("--journey", required=True, choices=sorted(JOURNEY_DEFAULT_ORGS))
    ap.add_argument("--orgs", type=int, default=0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", required=True, help="Output path for seed-manifest.json")
    ap.add_argument(
        "--storage-state", default="", help="Optional Playwright storageState.json path"
    )
    ap.add_argument("--frontend-origin", default="http://frontend:8080")
    ap.add_argument("--no-reset", action="store_true")
    return ap.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    num_orgs = args.orgs if args.orgs > 0 else JOURNEY_DEFAULT_ORGS[args.journey]
    manifest = seed_all(
        journey=args.journey,
        num_orgs=num_orgs,
        seed=args.seed,
        manifest_out=pathlib.Path(args.out),
        storage_state_out=pathlib.Path(args.storage_state)
        if args.storage_state
        else None,
        frontend_origin=args.frontend_origin,
        reset_first=not args.no_reset,
    )
    print(f"seeded {len(manifest['orgs'])} orgs for {args.journey} -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
