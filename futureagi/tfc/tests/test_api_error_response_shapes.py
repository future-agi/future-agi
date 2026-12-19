import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SOURCE_ROOT = REPO_ROOT / "futureagi"

RAW_ERROR_KEYS = {"error", "detail"}
MESSAGE_KEY = "message"

PROTOCOL_COMPATIBILITY_ALLOWLIST = {
    Path("futureagi/mcp_server/views/oauth.py"): (
        "OAuth 2.0 token endpoints must return RFC-compatible error bodies."
    ),
    Path("futureagi/tracer/views/insights_evidence.py"): (
        "The internal Insights evidence broker answers the Omega agent in the "
        "insights-agent/v2 error shape ({error: {code, message}}) it parses."
    ),
    Path("futureagi/tracer/views/omega_run_events.py"): (
        "The B8 deployment run-event intake implements the "
        "omega-deploy-run-event/v1 conformance envelope ({error: {code, message}})."
    ),
    Path("futureagi/accounts/views/step_up.py"): (
        "The step-up re-auth endpoints return {error, error_code} per "
        "StepUpErrorResponseSerializer so the client distinguishes invalid/unavailable/rate-limited."
    ),
}

RAW_ERROR_DEBT_BY_FILE = {
    # Tracked debt from #12748 (Omega 1.0 datasets and experiments run routes):
    # these four views still answer some refusals with raw error bodies. The
    # move to the common error envelope is handed back to #12748's author.
    Path("futureagi/model_hub/views/dataset_quick_tests.py"): 4,
    Path("futureagi/model_hub/views/experiment_iterate.py"): 4,
    Path("futureagi/model_hub/views/experiment_run_control.py"): 1,
    Path("futureagi/model_hub/views/version_evaluations.py"): 1,
    Path("futureagi/accounts/admin.py"): 2,
    # A signed machine-to-machine route (no browser bearer, no API key): its four refusals are closed
    # code words. Its one caller, the EE daemon, reads only a refusal's status.
    Path("futureagi/accounts/views/omega_trigger_admission.py"): 4,
    # The cap ledger refusal's documented 409 has only code, message and
    # ledger_status (CapActivationConflictSerializer); a cap refusal.
    Path("futureagi/agentcc/services/cap_ledger_status.py"): 1,
    # MCP approvals: the documented error body is message only
    # (MCPApprovalMessageSerializer); moving it needs the contract regenerated.
    Path("futureagi/agentcc/views/mcp_approvals.py"): 4,
    # MCP partner connections: "error" is a machine code that callers and six
    # test files read; the envelope's "error" is the message. Its own pair.
    Path("futureagi/agentcc/views/mcp_vendor_connections.py"): 11,
    # ee/cloud files are only visible to the scan when the private ee
    # overlay is checked out (CI, dev machines); harmless entries otherwise.
    Path("futureagi/ee/cloud/control_plane/activation.py"): 8,
    Path("futureagi/ee/cloud/control_plane/views.py"): 10,
    Path("futureagi/model_hub/views/develop_dataset.py"): 10,
    # Datasets V2 sharing and schema refusals keep the dataset screens' existing
    # {status, error|message} body, as develop_dataset.py does.
    Path("futureagi/model_hub/services/dataset_schema.py"): 1,
    Path("futureagi/model_hub/services/dataset_share.py"): 1,
    Path("futureagi/model_hub/views/dataset_optimization.py"): 8,
    Path("futureagi/model_hub/views/experiments.py"): 1,
    # Experiment submit refusals (autocommit, cancelled or unconfirmed
    # admission) carry status, code and detail; the experiment create flow
    # (createAdmission.js) reads the code.
    Path("futureagi/model_hub/services/experiment_submit.py"): 3,
    # Hosted harness endpoints predate the common response envelope. Keep the
    # current counts explicit so additions still fail this guard while the
    # existing responses are migrated without breaking UI clients.
    Path("futureagi/simulate/services/harness_provider.py"): 52,
    Path("futureagi/simulate/views/harness_environment.py"): 18,
    Path("futureagi/simulate/views/harness_job.py"): 9,
    Path("futureagi/simulate/views/hosted_harness.py"): 1,
    Path("futureagi/simulate/views/preview_pagination.py"): 1,
    Path("futureagi/tracer/views/annotation.py"): 1,
    Path("futureagi/tracer/views/charts.py"): 1,
}


def _iter_source_files():
    for path in SOURCE_ROOT.rglob("*.py"):
        relative = path.relative_to(REPO_ROOT)
        if (
            "tests" in relative.parts
            or "migrations" in relative.parts
            or any(part.startswith(".") for part in relative.parts)
        ):
            continue
        yield path


def _call_name(call):
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _dict_arg(call):
    if call.args and isinstance(call.args[0], ast.Dict):
        return call.args[0]
    for keyword in call.keywords:
        if keyword.arg == "data" and isinstance(keyword.value, ast.Dict):
            return keyword.value
    return None


def _literal_keys(dictionary):
    keys = set()
    for key in dictionary.keys:
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.add(key.value)
    return keys


def _status_code(call):
    for keyword in call.keywords:
        if keyword.arg != "status":
            continue
        value = keyword.value
        if isinstance(value, ast.Constant) and isinstance(value.value, int):
            return value.value
        if isinstance(value, ast.Attribute) and value.attr.startswith("HTTP_"):
            _, code, *_ = value.attr.split("_", 2)
            if code.isdigit():
                return int(code)
    return None


def _is_raw_error_response(call):
    if _call_name(call) not in {"Response", "JsonResponse"}:
        return False
    dictionary = _dict_arg(call)
    if dictionary is None:
        return False

    keys = _literal_keys(dictionary)
    if {"type", "code", "detail"}.issubset(keys):
        return False
    status_code = _status_code(call)
    if keys & RAW_ERROR_KEYS:
        return status_code is None or status_code >= 400
    if MESSAGE_KEY in keys and status_code is not None and status_code >= 400:
        return True
    return False


def _raw_error_counts_by_file():
    counts = {}

    for path in _iter_source_files():
        relative = path.relative_to(REPO_ROOT)
        if relative in PROTOCOL_COMPATIBILITY_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not _is_raw_error_response(node):
                continue
            counts[relative] = counts.get(relative, 0) + 1
    return counts


def test_product_api_errors_use_common_envelope_or_tracked_burn_down_debt():
    current_counts = _raw_error_counts_by_file()

    new_debt = sorted(set(current_counts) - set(RAW_ERROR_DEBT_BY_FILE))
    increased_debt = {
        str(path): {
            "baseline": RAW_ERROR_DEBT_BY_FILE[path],
            "current": current_counts[path],
        }
        for path in current_counts
        if path in RAW_ERROR_DEBT_BY_FILE
        and current_counts[path] > RAW_ERROR_DEBT_BY_FILE[path]
    }

    assert new_debt == []
    assert increased_debt == {}
