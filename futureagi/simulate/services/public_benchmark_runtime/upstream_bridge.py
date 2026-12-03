"""Upstream τ-bench / τ²-bench checkout resolution, caching, live parity, and executable archive helpers.

Delegates all real upstream loading, tool execution, and live parity replay
directly to ``fi.alk.bench.upstream_tau`` and ``fi.alk.bench.tau_world_runner``
when an upstream checkout path is configured, and returns ``(None, None)`` when
unconfigured so offline bundled-fixture paths stay 100% backwards compatible.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from django.conf import settings

from simulate.services.hosted_harness import HostedHarnessError

VERIFICATION_MODE_PINNED_REPLAY = "pinned_reference_replay"
VERIFICATION_MODE_LIVE_WORLD_REPLAY = "live_upstream_world_replay"
SOURCE_MODE_UPSTREAM_CHECKOUT = "upstream_checkout"
SOURCE_MODE_PINNED_ARCHIVE = "pinned_archive"
SOURCE_MODE_BUNDLED_FIXTURES = "bundled_fixtures"
WORLD_RUNTIME_TAU_BENCH = "tau_bench_world"
WORLD_RUNTIME_TAU2_BENCH = "tau2_bench_world"
DB_HASH_ALGO_TAU_BENCH = "tau_bench_consistent_hash"
DB_HASH_ALGO_TAU2 = "tau2_dict_hash"
DB_HASH_ALGO_CANONICAL_JSON = "canonical_json"

_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
_DOMAIN_CACHE_LOCK = threading.RLock()
_DOMAIN_CACHE: dict[tuple[str, str, str], tuple[Any, Any]] = {}


def clear_upstream_domain_cache() -> None:
    """Clear the cached upstream domain bundles (primarily for test isolation)."""
    with _DOMAIN_CACHE_LOCK:
        _DOMAIN_CACHE.clear()


def safe_task_slug(task_id: str) -> str:
    """Convert any upstream task ID into a collision-free, filesystem-safe slug matching ALK."""
    try:
        from fi.alk.bench import tau_world_runner

        alk_slug_fn = getattr(tau_world_runner, "safe_task_slug", None) or getattr(
            tau_world_runner, "_safe_task_slug", None
        )
        if callable(alk_slug_fn):
            return str(alk_slug_fn(task_id))
    except ImportError:
        pass

    if _SAFE_SLUG_RE.match(task_id) and task_id not in (".", ".."):
        return task_id
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", task_id).strip("._-")[:48] or "task"
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}__{digest}"


def configured_upstream_source_path(spec: Any) -> str | None:
    """Return configured local upstream checkout path for τ-bench / τ²-bench if it exists."""
    if spec.id in ("tau-bench-retail", "tau-bench-airline"):
        raw = (
            getattr(settings, "HARNESS_TAU_BENCH_PATH", None)
            or os.environ.get("HARNESS_TAU_BENCH_PATH")
            or os.environ.get("ALK_TAU_BENCH_PATH")
        )
    elif spec.id == "tau2-bench":
        raw = (
            getattr(settings, "HARNESS_TAU2_BENCH_PATH", None)
            or os.environ.get("HARNESS_TAU2_BENCH_PATH")
            or os.environ.get("ALK_TAU2_BENCH_PATH")
        )
    else:
        return None
    if not raw:
        return None
    candidate = str(raw).strip()
    if not candidate:
        return None
    path = Path(candidate)
    if not path.exists():
        return None
    return str(path.resolve())


def import_alk_upstream_modules() -> tuple[Any, Any]:
    """Import ALK's upstream tau loader and live world runner directly (never duplicated)."""
    try:
        from fi.alk.bench import tau_world_runner, upstream_tau
    except ImportError as exc:
        raise HostedHarnessError(
            "upstream_benchmark_runtime_unavailable",
            (
                "Configured upstream benchmark checkout requires "
                "fi.alk.bench.upstream_tau and fi.alk.bench.tau_world_runner."
            ),
            status_code=503,
        ) from exc
    return upstream_tau, tau_world_runner


def world_runtime_for_spec(spec: Any, *, has_upstream: bool) -> str | None:
    if not has_upstream:
        return None
    if spec.id in ("tau-bench-retail", "tau-bench-airline"):
        return WORLD_RUNTIME_TAU_BENCH
    if spec.id == "tau2-bench":
        return WORLD_RUNTIME_TAU2_BENCH
    return None


def source_mode_for_spec(spec: Any, source: Any = None) -> str:
    if source is not None:
        return str(
            getattr(source, "source_mode", None) or SOURCE_MODE_UPSTREAM_CHECKOUT
        )
    if configured_upstream_source_path(spec) is not None:
        return SOURCE_MODE_UPSTREAM_CHECKOUT
    return SOURCE_MODE_BUNDLED_FIXTURES


def _source_path_mtime_fingerprint(
    source_path: str, *, domain: str | None = None
) -> str:
    """Compute a content+stat fingerprint over git HEAD/refs and domain source/data files."""
    root = Path(source_path)
    hasher = hashlib.sha256()

    git_dir = root / ".git"
    head_file = git_dir / "HEAD"
    try:
        if head_file.is_file():
            head_text = head_file.read_text(encoding="utf-8", errors="replace").strip()
            hasher.update(f"HEAD:{head_text}\n".encode())
            if head_text.startswith("ref:"):
                ref_path = git_dir / head_text[len("ref:") :].strip()
                if ref_path.is_file():
                    hasher.update(
                        f"REF:{ref_path.read_text(encoding='utf-8', errors='replace').strip()}\n".encode()
                    )
        packed_refs = git_dir / "packed-refs"
        if packed_refs.is_file():
            st = packed_refs.stat()
            hasher.update(f"PACKED:{st.st_mtime_ns}:{st.st_size}\n".encode())
    except OSError:
        pass

    scan_dirs: list[Path] = []
    if domain:
        scan_dirs.extend(
            [
                root / "tau_bench" / "envs" / domain,
                root / "data" / "tau2" / "domains" / domain,
                root / "src" / "tau2" / "domains" / domain,
            ]
        )
    else:
        scan_dirs.extend(
            [
                root / "tau_bench" / "envs",
                root / "data" / "tau2" / "domains",
            ]
        )

    for scan_dir in scan_dirs:
        if not scan_dir.is_dir():
            continue
        try:
            for file_path in sorted(scan_dir.rglob("*")):
                if (
                    "__pycache__" in file_path.parts
                    or file_path.suffix == ".pyc"
                    or not file_path.is_file()
                ):
                    continue
                st = file_path.stat()
                rel = file_path.relative_to(root).as_posix()
                hasher.update(f"F:{rel}:{st.st_mtime_ns}:{st.st_size}\n".encode())
        except OSError:
            continue

    return hasher.hexdigest()


def load_platform_upstream_domain(spec: Any) -> tuple[Any, Any]:
    """Load and cache the real upstream τ-bench / τ²-bench domain bundle via ALK when configured.

    Returns ``(None, None)`` when no upstream checkout path is configured so
    offline tests remain 100% backwards compatible with bundled fixtures.
    Thread-safe cache serializes cold loads so concurrent requests cannot race
    on ``sys.path`` / ``sys.modules`` or re-parse 2285 tau2 tasks on every catalog GET.
    """
    source_path = configured_upstream_source_path(spec)
    if source_path is None:
        return None, None

    mtime_fp = _source_path_mtime_fingerprint(
        source_path, domain=getattr(spec, "domain", None)
    )
    cache_key = (str(spec.id), source_path, mtime_fp)
    with _DOMAIN_CACHE_LOCK:
        cached = _DOMAIN_CACHE.get(cache_key)
        if cached is not None:
            return cached

        upstream_tau, _ = import_alk_upstream_modules()
        try:
            source = upstream_tau.resolve_upstream_tau_source(
                spec.id, upstream_source_path=source_path
            )
            if source is None:
                raise HostedHarnessError(
                    "upstream_benchmark_source_invalid",
                    f"Configured upstream path {source_path!r} is not a valid {spec.id} source.",
                    status_code=409,
                )
            if bool(getattr(source, "is_dirty", False)):
                raise HostedHarnessError(
                    "upstream_benchmark_source_dirty",
                    (
                        f"Configured upstream checkout for {spec.id} at {source_path!r} "
                        "has uncommitted/dirty working tree changes; commit or clean it first."
                    ),
                    status_code=409,
                )
            if spec.id in ("tau-bench-retail", "tau-bench-airline"):
                domain_bundle = upstream_tau.load_upstream_tau_bench_domain(
                    source, spec.domain
                )
            elif spec.id == "tau2-bench":
                domain_bundle = upstream_tau.load_upstream_tau2_domain(
                    source, domain=spec.domain
                )
            else:
                return None, None
        except HostedHarnessError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HostedHarnessError(
                "upstream_benchmark_load_failed",
                f"Failed to load upstream {spec.id} domain from {source_path!r}: {exc}",
                status_code=409,
            ) from exc

        # Evict any older fingerprint entries for the same (spec.id, source_path)
        stale_keys = [
            key
            for key in _DOMAIN_CACHE
            if key[0] == str(spec.id) and key[1] == source_path and key != cache_key
        ]
        for stale in stale_keys:
            _DOMAIN_CACHE.pop(stale, None)
        _DOMAIN_CACHE[cache_key] = (source, domain_bundle)
        return source, domain_bundle


def assert_upstream_revision_matches(
    source: Any,
    *,
    requested_revision: str,
    benchmark_id: str,
) -> None:
    """Fail closed when the mounted upstream checkout is dirty or does not match the pinned revision."""
    if bool(getattr(source, "is_dirty", False)):
        raise HostedHarnessError(
            "upstream_benchmark_source_dirty",
            (
                f"Mounted upstream checkout for {benchmark_id} has uncommitted/dirty "
                "working tree changes; commit or clean the checkout before proceeding."
            ),
            status_code=409,
        )
    actual = str(getattr(source, "upstream_revision", "") or "").strip().lower()
    requested = str(requested_revision or "").strip().lower()
    if not actual or actual == "local-checkout":
        raise HostedHarnessError(
            "upstream_revision_unpinned",
            (
                f"Upstream checkout for {benchmark_id} has unpinned revision "
                f"{actual or 'unknown'!r}; a real git commit matching {requested_revision!r} is required."
            ),
            status_code=409,
        )
    if not requested:
        raise HostedHarnessError(
            "upstream_revision_mismatch",
            f"Requested upstream revision for {benchmark_id} is empty.",
            status_code=409,
        )
    matches = actual == requested or (
        len(requested) >= 7 and actual.startswith(requested)
    )
    if not matches:
        raise HostedHarnessError(
            "upstream_revision_mismatch",
            (
                f"Mounted upstream checkout for {benchmark_id} is at revision {actual[:12]!r}, "
                f"which does not match requested pinned revision {requested_revision!r}."
            ),
            status_code=409,
        )


def assert_upstream_source_digest_unchanged(
    source: Any,
    parity_report: Mapping[str, Any],
    *,
    benchmark_id: str,
) -> None:
    """Fail closed at lock time if the mounted upstream checkout changed since parity verification."""
    if parity_report.get("verification_mode") != VERIFICATION_MODE_LIVE_WORLD_REPLAY:
        return
    if source is None:
        raise HostedHarnessError(
            "upstream_source_unavailable",
            (
                f"Live-world parity for {benchmark_id} requires the same mounted "
                "upstream checkout at lock time."
            ),
            status_code=409,
        )
    expected_digest = str(parity_report.get("fixture_digest") or "").strip()
    actual_digest = str(getattr(source, "source_digest", "") or "").strip()
    if not expected_digest or not actual_digest or actual_digest != expected_digest:
        raise HostedHarnessError(
            "upstream_source_digest_mismatch",
            (
                f"Upstream checkout digest changed between parity verification "
                f"({expected_digest[:19]!r}) and lock ({actual_digest[:19]!r}); "
                "re-run parity check before locking."
            ),
            status_code=409,
        )


def task_attr(task: Any, *names: str, default: Any = None) -> Any:
    if isinstance(task, Mapping):
        for name in names:
            if name in task and task[name] is not None:
                return task[name]
        return default
    for name in names:
        value = getattr(task, name, None)
        if value is not None:
            return value
    return default


def upstream_task_id(task: Any) -> str:
    return str(task_attr(task, "task_id", "id", "scenario_key", default="")).strip()


def upstream_tasks_by_split(spec: Any, domain_bundle: Any) -> dict[str, list[Any]]:
    """Extract ordered ``{"train": [...], "validation": [...], "test": [...]}`` tasks."""
    result: dict[str, list[Any]] = {"train": [], "validation": [], "test": []}
    if domain_bundle is None:
        return result

    base_task_ids = getattr(domain_bundle, "base_task_ids", None)
    tasks_by_id = getattr(domain_bundle, "tasks_by_id", None)
    if spec.id == "tau2-bench" and base_task_ids and isinstance(tasks_by_id, Mapping):
        result["test"] = [
            tasks_by_id[tid] for tid in base_task_ids if tid in tasks_by_id
        ]
        if result["test"]:
            return result

    raw_splits = getattr(domain_bundle, "tasks_by_split", None)
    if isinstance(raw_splits, Mapping):
        if spec.id == "tau2-bench":
            base_tasks = raw_splits.get("base")
            if base_tasks is not None:
                result["test"] = list(base_tasks)
            else:
                test_tasks = list(raw_splits.get("test") or [])
                train_tasks = list(raw_splits.get("train") or [])
                if spec.test_only:
                    result["test"] = [*test_tasks, *train_tasks]
                else:
                    result["train"] = train_tasks
                    result["test"] = test_tasks
        else:
            if not spec.test_only:
                result["train"] = list(raw_splits.get("train") or [])
            val_tasks = raw_splits.get("validation")
            if val_tasks is None:
                val_tasks = raw_splits.get("dev")
            result["validation"] = list(val_tasks or [])
            result["test"] = list(raw_splits.get("test") or [])
        return result

    train_attr = getattr(domain_bundle, "train_tasks", None)
    val_attr = getattr(domain_bundle, "validation_tasks", None)
    if val_attr is None:
        val_attr = getattr(domain_bundle, "dev_tasks", None)
    test_attr = getattr(domain_bundle, "test_tasks", None)
    all_tasks = getattr(domain_bundle, "tasks", None)

    if train_attr is not None or val_attr is not None or test_attr is not None:
        if not spec.test_only:
            result["train"] = list(train_attr or [])
        result["validation"] = list(val_attr or [])
        result["test"] = list(test_attr or [])
        return result

    if all_tasks is not None:
        for task in all_tasks:
            split_name = str(task_attr(task, "split", default="test")).strip().lower()
            if split_name == "dev":
                split_name = "validation"
            if spec.test_only or split_name not in result:
                split_name = "test"
            result[split_name].append(task)
    return result


def serialize_action_list(raw_actions: Any) -> list[Any]:
    serialized: list[Any] = []
    for item in raw_actions or ():
        if isinstance(item, Mapping):
            serialized.append(dict(item))
        elif hasattr(item, "name"):
            entry: dict[str, Any] = {"name": str(item.name)}
            kwargs = getattr(item, "kwargs", None)
            if kwargs is None:
                kwargs = getattr(item, "arguments", None)
            if isinstance(kwargs, Mapping):
                entry["kwargs"] = dict(kwargs)
            requestor = getattr(item, "requestor", None)
            if requestor is not None:
                entry["requestor"] = str(requestor)
            compare_args = getattr(item, "compare_args", None)
            if compare_args is not None:
                entry["compare_args"] = list(compare_args)
            serialized.append(entry)
        else:
            serialized.append(str(item))
    return serialized


def upstream_task_instruction(
    spec: Any,
    upstream_revision: str,
    task_id: str,
    task_obj: Any,
) -> str:
    direct = task_attr(task_obj, "instruction", "user_instruction", default=None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    scenario = task_attr(task_obj, "user_scenario", default=None)
    if isinstance(scenario, Mapping):
        instructions = scenario.get("instructions")
        if isinstance(instructions, str) and instructions.strip():
            return instructions.strip()
        if isinstance(instructions, Mapping):
            parts = [
                str(instructions.get(key) or "").strip()
                for key in ("reason_for_call", "known_info", "task_instructions")
                if str(instructions.get(key) or "").strip()
            ]
            if parts:
                return " ".join(parts)
    return (
        f"{spec.name} task {task_id} ({spec.upstream}@{upstream_revision}): "
        f"resolve the user's {spec.domain} request according to policy."
    )


def upstream_tools_and_policy(
    spec: Any,
    domain_bundle: Any,
    executable_world_files: Mapping[str, bytes],
    *,
    fallback_tools: list[dict[str, Any]],
    fallback_policy: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract real upstream OpenAI tool definitions and policy/wiki text for sealed release metadata."""
    tools_doc: list[dict[str, Any]] = []
    raw_tools_schema = executable_world_files.get("world/tools_schema.json")
    if raw_tools_schema:
        try:
            parsed = json.loads(raw_tools_schema.decode("utf-8"))
            if isinstance(parsed, list):
                tools_doc = [item for item in parsed if isinstance(item, dict)]
            elif isinstance(parsed, Mapping):
                combined: list[dict[str, Any]] = []
                for key in ("agent_tools", "tools", "user_tools"):
                    section = parsed.get(key)
                    if isinstance(section, list):
                        combined.extend(
                            item for item in section if isinstance(item, dict)
                        )
                tools_doc = combined
        except (UnicodeDecodeError, json.JSONDecodeError):
            tools_doc = []
    if not tools_doc:
        for attr in ("tools_info", "tools_schema", "agent_tools_info"):
            section = getattr(domain_bundle, attr, None)
            if isinstance(section, Sequence) and not isinstance(section, (str, bytes)):
                tools_doc.extend(
                    dict(item) for item in section if isinstance(item, Mapping)
                )
        user_tools = getattr(domain_bundle, "user_tools_info", None)
        if isinstance(user_tools, Sequence) and not isinstance(
            user_tools, (str, bytes)
        ):
            tools_doc.extend(
                dict(item) for item in user_tools if isinstance(item, Mapping)
            )
    if not tools_doc:
        tools_doc = fallback_tools
    else:
        normalized_tools: list[dict[str, Any]] = []
        for item in tools_doc:
            if not isinstance(item, Mapping):
                continue
            entry = dict(item)
            fn = entry.get("function")
            if isinstance(fn, Mapping):
                if not entry.get("name") and fn.get("name"):
                    entry["name"] = str(fn["name"])
                if not entry.get("description") and fn.get("description"):
                    entry["description"] = str(fn["description"])
                if "parameters" not in entry and isinstance(
                    fn.get("parameters"), Mapping
                ):
                    entry["parameters"] = dict(fn["parameters"])
            if entry.get("name"):
                normalized_tools.append(entry)
        tools_doc = normalized_tools or fallback_tools

    policy_text = ""
    for rel_key in ("world/wiki.md", "world/policy.md"):
        raw_policy = executable_world_files.get(rel_key)
        if raw_policy:
            policy_text = raw_policy.decode("utf-8", errors="replace").strip()
            break
    if not policy_text:
        raw_attr = getattr(domain_bundle, "wiki", None) or getattr(
            domain_bundle, "policy", None
        )
        if isinstance(raw_attr, str):
            policy_text = raw_attr.strip()

    raw_rules: list[str] = []
    raw_rules_bytes = executable_world_files.get("world/rules.json")
    if raw_rules_bytes:
        try:
            parsed_rules = json.loads(raw_rules_bytes.decode("utf-8"))
            if isinstance(parsed_rules, list):
                raw_rules = [str(r) for r in parsed_rules if str(r).strip()]
        except (UnicodeDecodeError, json.JSONDecodeError):
            raw_rules = []
    if not raw_rules:
        attr_rules = getattr(domain_bundle, "rules", None)
        if isinstance(attr_rules, Sequence) and not isinstance(
            attr_rules, (str, bytes)
        ):
            raw_rules = [str(r) for r in attr_rules if str(r).strip()]

    rules_entries = [
        {
            "id": f"{spec.domain}_rule_{idx}",
            "class": "agent_policy",
            "text": rule_text,
        }
        for idx, rule_text in enumerate(raw_rules, start=1)
    ]
    if not rules_entries and policy_text:
        rules_entries = [
            {
                "id": f"{spec.domain}_upstream_policy",
                "class": "agent_policy",
                "text": policy_text[:2000],
            }
        ]
    policy_doc: dict[str, Any] = {
        "rules": rules_entries or fallback_policy["rules"],
    }
    if policy_text:
        policy_doc["wiki"] = policy_text
        policy_doc["policy"] = policy_text
    return tools_doc, policy_doc


def build_upstream_verifier_doc(
    spec: Any,
    task_id: str,
    task_obj: Any,
    domain_bundle: Any,
    upstream_tau: Any,
    *,
    tau2_runner: Any = None,
) -> tuple[str, dict[str, Any]]:
    """Build held-out ``verifier/scenarios/<slug>.json`` ground truth (NEVER agent-visible)."""
    gold_actions = serialize_action_list(
        task_attr(task_obj, "gold_actions", "actions", default=[])
    )
    expected_outputs = [
        str(out)
        for out in (
            task_attr(
                task_obj, "expected_outputs", "outputs", "communicate_info", default=[]
            )
            or ()
        )
    ]
    if spec.id in ("tau-bench-retail", "tau-bench-airline"):
        expected_db_hash = task_attr(task_obj, "expected_db_hash", default=None)
        if not expected_db_hash:
            try:
                expected_db_hash = upstream_tau.compute_tau_bench_expected_db_hash(
                    domain_bundle, task_obj
                )
            except HostedHarnessError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise HostedHarnessError(
                    "benchmark_ground_truth_failed",
                    (
                        f"Failed to compute upstream ground truth for {spec.id} "
                        f"task {task_id!r}: {exc}"
                    ),
                    status_code=409,
                ) from exc
        base_verifier = (
            task_obj.to_verifier_dict(
                expected_db_hash=str(expected_db_hash),
                db_hash_algorithm=DB_HASH_ALGO_TAU_BENCH,
            )
            if hasattr(task_obj, "to_verifier_dict")
            else {}
        )
        verifier_doc: dict[str, Any] = {
            **base_verifier,
            "task_id": task_id,
            "grader_kind": spec.grader_kind,
            "expected_db_hash": str(expected_db_hash),
            "expected_user_db_hash": None,
            "db_hash_algorithm": DB_HASH_ALGO_TAU_BENCH,
            "gold_actions": gold_actions,
            "expected_outputs": expected_outputs,
            "required_actions": [],
            "required_assertions": [],
            "env_assertions": [],
            "reward_basis": ["DB", "COMMUNICATE"],
        }
        tests_summary = "Verify upstream τ-bench consistent_hash final DB state and required outputs."
        return tests_summary, verifier_doc

    # tau2-bench dual-control held-out ground truth
    expected_db_hash = task_attr(task_obj, "expected_db_hash", default=None)
    expected_user_db_hash = task_attr(task_obj, "expected_user_db_hash", default=None)
    if not expected_db_hash and tau2_runner is not None:
        try:
            gt = tau2_runner.expected_ground_truth(task_id)
        except HostedHarnessError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HostedHarnessError(
                "benchmark_ground_truth_failed",
                (
                    f"Failed to compute upstream ground truth for {spec.id} "
                    f"task {task_id!r}: {exc}"
                ),
                status_code=409,
            ) from exc
        expected_db_hash = gt.get("expected_db_hash")
        expected_user_db_hash = gt.get("expected_user_db_hash")
    raw_required_actions = task_attr(task_obj, "required_actions", default=None)
    required_actions = (
        serialize_action_list(raw_required_actions)
        if raw_required_actions is not None
        else gold_actions
    )
    required_assertions = [
        str(a)
        for a in (
            task_attr(task_obj, "required_assertions", "nl_assertions", default=[])
            or ()
        )
    ]
    raw_env_assertions = task_attr(task_obj, "env_assertions", default=[]) or []
    env_assertions = [
        dict(item) if isinstance(item, Mapping) else {"assertion": str(item)}
        for item in raw_env_assertions
    ]
    reward_basis = [
        str(rb)
        for rb in (
            task_attr(task_obj, "reward_basis", default=("DB", "COMMUNICATE")) or ()
        )
        if str(rb).strip()
    ]
    base_verifier = (
        task_obj.to_verifier_dict(
            expected_db_hash=str(expected_db_hash) if expected_db_hash else None,
            expected_user_db_hash=(
                str(expected_user_db_hash) if expected_user_db_hash else None
            ),
            db_hash_algorithm=DB_HASH_ALGO_TAU2,
        )
        if hasattr(task_obj, "to_verifier_dict")
        else {}
    )
    verifier_doc = {
        **base_verifier,
        "task_id": task_id,
        "grader_kind": spec.grader_kind,
        "expected_db_hash": str(expected_db_hash) if expected_db_hash else None,
        "expected_user_db_hash": (
            str(expected_user_db_hash) if expected_user_db_hash else None
        ),
        "db_hash_algorithm": DB_HASH_ALGO_TAU2,
        "gold_actions": gold_actions,
        "expected_outputs": expected_outputs,
        "required_actions": required_actions,
        "required_assertions": required_assertions,
        "nl_assertions": required_assertions,
        "env_assertions": env_assertions,
        "reward_basis": reward_basis,
    }
    tests_summary = (
        "Verify τ²-bench dual-control DB hash, user DB hash, required actions, "
        "env assertions, communication checks, and pinned NL assertions."
    )
    return tests_summary, verifier_doc


def evaluate_live_upstream_parity(
    spec: Any,
    *,
    source_path: str,
    upstream_revision: str,
    runtime_config: Mapping[str, Any],
    repeats: int,
    drift_fn: Callable[[Any, Mapping[str, Any]], tuple[str, Any, Any] | None],
    drift_mismatch_fn: Callable[..., dict[str, Any]],
    reference_agent_name: str,
) -> dict[str, Any]:
    """Run real live upstream world replay parity verification via ALK with strict revision pinning."""
    upstream_tau, tau_world_runner = import_alk_upstream_modules()
    try:
        source = upstream_tau.resolve_upstream_tau_source(
            spec.id, upstream_source_path=source_path
        )
        if source is None:
            raise HostedHarnessError(
                "upstream_benchmark_source_invalid",
                f"Configured upstream path {source_path!r} is not a valid {spec.id} source.",
                status_code=409,
            )
        assert_upstream_revision_matches(
            source,
            requested_revision=upstream_revision,
            benchmark_id=spec.id,
        )
        live_report = tau_world_runner.run_live_upstream_parity(
            spec.id,
            source=source,
            runtime_config=dict(runtime_config),
            upstream_runtime_config=dict(spec.upstream_runtime_config),
        )
    except HostedHarnessError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HostedHarnessError(
            "live_parity_execution_failed",
            f"Live upstream parity execution failed for {spec.id}: {exc}",
            status_code=409,
        ) from exc

    raw_rows = list(live_report.get("rows") or [])
    rows = [
        {
            "task": str(row["task"]),
            "upstream": str(row["upstream"]),
            "hosted": str(row["hosted"]),
            "match": bool(row["match"]),
            "known_failure": bool(row.get("known_failure")),
        }
        for row in raw_rows
    ]
    drift = drift_fn(spec, runtime_config)
    mismatch = live_report.get("mismatch")
    if drift is not None and mismatch is None:
        mismatch = drift_mismatch_fn(
            rows[0]["task"] if rows else spec.known_failure_task,
            drift,
        )

    total = int(live_report.get("total", len(rows)))
    matched_count = int(
        live_report.get("matched", sum(1 for row in rows if row["match"]))
    )
    known_failure_rows = [row for row in rows if row["known_failure"]]
    known_failures = int(live_report.get("known_failures", len(known_failure_rows)))
    known_failure_task = str(
        live_report.get("known_failure_task")
        or (
            known_failure_rows[0]["task"]
            if known_failure_rows
            else spec.known_failure_task
        )
    )
    known_failure_matched = bool(
        live_report.get(
            "known_failure_matched",
            bool(known_failure_rows)
            and all(
                row["match"] and row["upstream"] == "fail" and row["hosted"] == "fail"
                for row in known_failure_rows
            ),
        )
    )
    is_matched = (
        total > 0
        and matched_count == total
        and mismatch is None
        and drift is None
        and known_failures >= 1
        and known_failure_matched
    )
    source_mode = str(
        live_report.get("source_mode") or source_mode_for_spec(spec, source)
    )
    world_runtime = (
        str(
            live_report.get("world_runtime")
            or world_runtime_for_spec(spec, has_upstream=True)
            or ""
        )
        or None
    )
    return {
        "benchmark_id": spec.id,
        "upstream_revision": upstream_revision,
        "matched": matched_count,
        "total": total,
        "is_matched": is_matched,
        "known_failures": known_failures,
        "known_failure_task": known_failure_task,
        "known_failure_matched": known_failure_matched,
        "reference_agent": str(
            live_report.get("reference_agent") or reference_agent_name
        ),
        "verification_mode": VERIFICATION_MODE_LIVE_WORLD_REPLAY,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "fixture_digest": str(live_report.get("fixture_digest") or ""),
        "rows": rows,
        "mismatch": mismatch,
        **spec.determinism_metadata(repeats=repeats),
    }
