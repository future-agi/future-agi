"""Submit a Future AGI evaluation run, wait for its verdict, and gate the job.

Called by action.yml with its inputs in GATE_* and FI_* environment variables.
It uses only the standard library so it runs on any runner with python3.
"""

import email.utils
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple

PIPELINE_PATH = "/sdk/api/v1/evaluate-pipeline/"
COMMENT_MARKER = "<!-- futureagi-eval-gate:{project} -->"
DEFAULT_BASE_URL = "https://api.futureagi.com"
DEFAULT_COMMENT_AUTHOR = "github-actions[bot]"
REQUEST_TIMEOUT_SECONDS = 60
# The API limits how often a key may read runs; polling faster gains nothing.
MIN_POLL_INTERVAL_SECONDS = 5
# Longest wait honoured from a Retry-After header; the timeout still applies.
MAX_RETRY_AFTER_SECONDS = 300


class GateError(Exception):
    """A problem that stops the gate from reaching a verdict."""


class RateLimited(GateError):
    """The API answered 429; ``retry_after`` is its Retry-After in seconds, or None."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class HttpResult(NamedTuple):
    status: int
    body: object
    headers: object


def _env(name, default=""):
    return os.environ.get(name, default).strip()


def _flag(name):
    return _env(name).lower() in ("1", "true", "yes")


def _positive_int(name, default, minimum=1):
    raw = _env(name) or str(default)
    try:
        value = int(raw)
    except ValueError as error:
        raise GateError(f"{name} must be a whole number, got {raw!r}.") from error
    if value <= 0:
        raise GateError(f"{name} must be greater than 0.")
    if value < minimum:
        raise GateError(f"{name} must be at least {minimum}.")
    return value


def _base_url(raw, allow_insecure_http):
    """The API URL the keys are sent to: absolute, https unless opted out."""
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise GateError("base-url must be an absolute https:// URL.")
    if parsed.username or parsed.password:
        raise GateError("base-url must not contain a user name or password.")
    if parsed.scheme == "http" and not allow_insecure_http:
        raise GateError(
            "base-url must use https: the API key and secret key are sent to "
            'it. Set allow-insecure-http to "true" only for a self-hosted '
            "install on a network you trust."
        )
    if parsed.scheme == "http":
        print(
            "::warning::base-url uses http, so the API key and secret key "
            "are sent unencrypted."
        )
    return raw.rstrip("/")


def _retry_after_seconds(headers, now=None):
    """Seconds a Retry-After header asks to wait, capped, or None without one."""
    value = headers.get("Retry-After") if headers is not None else None
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        seconds = int(value)
    else:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when is None:
            return None
        current = time.time() if now is None else now
        seconds = math.ceil(when.timestamp() - current)
    return min(max(seconds, 0), MAX_RETRY_AFTER_SECONDS)


def _load_json_file(path, label):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except OSError as error:
        raise GateError(f"Could not read {label} file {path!r}: {error}") from error
    except json.JSONDecodeError as error:
        raise GateError(f"{label} file {path!r} is not valid JSON: {error}") from error


def _thresholds():
    inline = _env("GATE_THRESHOLDS")
    path = _env("GATE_THRESHOLDS_FILE")
    if inline and path:
        raise GateError("Set thresholds or thresholds-file, not both.")
    if path:
        thresholds = _load_json_file(path, "thresholds")
    elif inline:
        try:
            thresholds = json.loads(inline)
        except json.JSONDecodeError as error:
            raise GateError(f"thresholds is not valid JSON: {error}") from error
    else:
        return None
    if not isinstance(thresholds, list):
        raise GateError("thresholds must be a JSON list.")
    return thresholds


def _origin(url):
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.scheme}://{parsed.hostname or ''}"


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect.

    Requests carry the API keys or the GitHub token in headers, and the default
    handler would resend them to whatever host, or plain-http URL, the
    Location names.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            fp.close()
        raise GateError(
            f"{_origin(req.full_url)} answered {code} with a redirect. The gate "
            "does not follow redirects, so credentials only go to the URL you "
            "configured; set it to the final API address."
        )


_OPENER = urllib.request.build_opener(_RefuseRedirects)


def _request(method, url, *, headers, body=None):
    """Send a JSON request and return its status, parsed body and headers.

    Redirects are refused (GateError), never followed.
    """
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers = {**headers, "Content-Type": "application/json"}
    request = urllib.request.Request(
        url, data=data, method=method, headers={"Accept": "application/json", **headers}
    )
    try:
        with _OPENER.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            status, raw, response_headers = (
                response.status,
                response.read(),
                response.headers,
            )
    except urllib.error.HTTPError as error:
        status, raw, response_headers = error.code, error.read(), error.headers
    except urllib.error.URLError as error:
        raise GateError(f"Could not reach {_origin(url)}: {error.reason}") from error
    if 300 <= status < 400:
        # A 3xx the redirect handler did not take, for example one without a
        # Location header.
        raise GateError(
            f"{_origin(url)} answered {status}; the gate does not follow redirects."
        )
    try:
        payload = json.loads(raw.decode("utf-8") or "null")
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = {"message": raw[:500].decode("utf-8", "replace")}
    return HttpResult(status, payload, response_headers)


def _error_text(payload):
    if not isinstance(payload, dict):
        return str(payload)
    errors = payload.get("errors")
    if errors:
        return json.dumps(errors, sort_keys=True)
    return str(payload.get("message") or payload.get("result") or payload)


class FutureAGIClient:
    def __init__(self, base_url, api_key, secret_key):
        # The keys go to this URL only: _request never follows a redirect.
        self.url = base_url.rstrip("/") + PIPELINE_PATH
        self.headers = {"X-Api-Key": api_key, "X-Secret-Key": secret_key}

    def submit(self, payload):
        status, body, _ = _request("POST", self.url, headers=self.headers, body=payload)
        if status == 400 and "already exists" in _error_text(body):
            raise GateError(
                f"A run for version {payload['version']!r} already exists, and "
                "its thresholds were fixed when it was submitted. Use a new "
                "version, for example one that includes github.run_attempt."
            )
        if status != 200:
            raise GateError(
                f"Submitting the run failed ({status}): {_error_text(body)}"
            )
        return body["result"]

    def fetch(self, project_name, version):
        query = urllib.parse.urlencode(
            {"project_name": project_name, "versions": version}
        )
        status, body, headers = _request(
            "GET", f"{self.url}?{query}", headers=self.headers
        )
        if status == 429:
            raise RateLimited(
                "The API is limiting how often runs are read.",
                _retry_after_seconds(headers),
            )
        if status != 200:
            raise GateError(f"Reading the run failed ({status}): {_error_text(body)}")
        return body["result"]


def _wait_for_run(
    client,
    project_name,
    version,
    timeout,
    interval,
    *,
    clock=time.monotonic,
    sleep=time.sleep,
):
    """Poll until the run's evaluations finish, backing off when rate limited."""
    deadline = clock() + timeout
    while True:
        try:
            result = client.fetch(project_name, version)
        except RateLimited as error:
            # Wait at least as long as the API asks, and never less than the
            # poll interval, instead of failing the job.
            wait = max(interval, error.retry_after or 0)
            state = "rate limited"
            message = "The API is rate limiting reads; checking again in {}s."
        else:
            if result.get("status") == "completed":
                for run in result.get("evaluation_runs") or []:
                    if run.get("version") == version:
                        return run
                raise GateError(f"The response did not include version {version!r}.")
            wait = interval
            state = "still processing"
            message = "Evaluations are still processing; checking again in {}s."

        remaining = deadline - clock()
        if remaining <= 0:
            if state == "rate limited":
                raise GateError(
                    f"The API was still rate limiting reads of version {version!r} "
                    f"after {timeout} seconds."
                )
            raise GateError(
                f"Evaluations for version {version!r} were still processing "
                f"after {timeout} seconds."
            )
        wait = min(wait, remaining)
        print(message.format(math.ceil(wait)))
        sleep(wait)


def _fmt(value, signed=False):
    if value is None:
        return "-"
    return f"{value:+g}" if signed else f"{value:g}"


def render_report(project_name, run, verdict):
    """Markdown summary of one verdict, for the step summary and PR comment."""
    status = verdict["status"]
    icon = {"pass": "PASS", "fail": "FAIL"}.get(status, "NO GATE")
    lines = [
        COMMENT_MARKER.format(project=project_name),
        f"### Future AGI eval gate: {icon}",
        "",
        f"Project `{project_name}`, version `{run['version']}`.",
    ]
    baseline_version = verdict.get("baseline_version")
    if baseline_version:
        if verdict.get("baseline_found"):
            lines.append(f"Compared with version `{baseline_version}`.")
        else:
            lines.append(f"Baseline version `{baseline_version}` was not found.")

    checks = verdict.get("checks") or []
    if checks:
        lines += [
            "",
            "| Eval | Result | Value | Minimum | Change | Max drop | Errored |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for check in checks:
            result = "pass" if check["passed"] else "fail"
            lines.append(
                f"| {check['eval_template']} | {result} | {_fmt(check['value'])} "
                f"| {_fmt(check['min_value'])} | {_fmt(check['delta'], True)} "
                f"| {_fmt(check['max_regression'])} | {check['failed_count']} |"
            )
        reasons = [
            f"- {check['eval_template']}: {reason}"
            for check in checks
            for reason in check.get("reasons") or []
        ]
        if reasons:
            lines += ["", *reasons]
    else:
        lines += ["", "No thresholds were set, so nothing was gated."]

    diff = [entry for entry in verdict.get("baseline_diff") or [] if "delta" in entry]
    if diff:
        lines += [
            "",
            "<details><summary>Change from the baseline</summary>",
            "",
            "| Eval | Value | Baseline | Change |",
            "| --- | --- | --- | --- |",
        ]
        for entry in diff:
            lines.append(
                f"| {entry['eval_template']} | {_fmt(entry['value'])} "
                f"| {_fmt(entry['baseline_value'])} "
                f"| {_fmt(entry['delta'], True)} |"
            )
        lines += ["", "</details>"]

    lines += ["", "Values are on the 0-100 scale of `results_summary`."]
    return "\n".join(lines) + "\n"


def _write_github_file(variable, text):
    path = os.environ.get(variable)
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)


def _set_outputs(**outputs):
    _write_github_file(
        "GITHUB_OUTPUT", "".join(f"{key}={value}\n" for key, value in outputs.items())
    )


def _pull_request_number():
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            event = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    pull_request = event.get("pull_request") or {}
    return pull_request.get("number")


def find_gate_comment(comments, marker, author):
    """The gate's earlier comment: it carries the marker and was posted by ``author``.

    Anyone can paste the public marker into a comment, so a comment by another
    account is never updated.
    """
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        login = (comment.get("user") or {}).get("login")
        if login == author and marker in (comment.get("body") or ""):
            return comment
    return None


def comment_on_pull_request(project_name, report):
    """Create or update the gate comment. Failures only warn."""
    token = _env("GATE_GITHUB_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY")
    number = _pull_request_number()
    if not (token and repository and number):
        print("::warning::Skipping the PR comment: this run is not for a PR.")
        return

    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    headers = {
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    comments_url = f"{api}/repos/{repository}/issues/{number}/comments"
    marker = COMMENT_MARKER.format(project=project_name)
    author = _env("GATE_COMMENT_AUTHOR") or DEFAULT_COMMENT_AUTHOR
    try:
        status, comments, _ = _request(
            "GET", f"{comments_url}?per_page=100", headers=headers
        )
        existing = None
        if status == 200 and isinstance(comments, list):
            existing = find_gate_comment(comments, marker, author)
        if existing:
            status, _, _ = _request(
                "PATCH", existing["url"], headers=headers, body={"body": report}
            )
        else:
            status, _, _ = _request(
                "POST", comments_url, headers=headers, body={"body": report}
            )
        if status not in (200, 201):
            print(
                f"::warning::Could not post the PR comment ({status}). The token "
                "needs pull-requests: write; fork PRs get a read-only token."
            )
    except GateError as error:
        print(f"::warning::Could not post the PR comment: {error}")


def run_gate():
    api_key = _env("FI_API_KEY")
    secret_key = _env("FI_SECRET_KEY")
    project_name = _env("GATE_PROJECT_NAME")
    version = _env("GATE_VERSION")
    for name, value in (
        ("api-key", api_key),
        ("secret-key", secret_key),
        ("project-name", project_name),
        ("version", version),
    ):
        if not value:
            raise GateError(f"The {name} input is required.")

    timeout = _positive_int("GATE_TIMEOUT_SECONDS", 900)
    interval = _positive_int(
        "GATE_POLL_INTERVAL_SECONDS", 15, minimum=MIN_POLL_INTERVAL_SECONDS
    )
    thresholds = _thresholds()
    baseline_version = _env("GATE_BASELINE_VERSION")
    eval_data_file = _env("GATE_EVAL_DATA_FILE")
    base_url = _base_url(
        _env("FI_BASE_URL") or DEFAULT_BASE_URL, _flag("GATE_ALLOW_INSECURE_HTTP")
    )
    client = FutureAGIClient(base_url, api_key, secret_key)

    if eval_data_file:
        if not thresholds and not baseline_version:
            raise GateError(
                "Set thresholds, thresholds-file or baseline-version; without "
                "them the run has no verdict to gate on."
            )
        eval_data = _load_json_file(eval_data_file, "eval-data")
        if not isinstance(eval_data, list) or not eval_data:
            raise GateError("eval-data-file must hold a non-empty JSON list.")
        payload = {
            "project_name": project_name,
            "version": version,
            "eval_data": eval_data,
        }
        if thresholds is not None:
            payload["thresholds"] = thresholds
        if baseline_version:
            payload["baseline_version"] = baseline_version
        accepted = client.submit(payload)
        print(f"Submitted evaluation run {accepted.get('evaluation_run_id')}.")
    elif thresholds is not None or baseline_version:
        raise GateError(
            "thresholds and baseline-version are stored when a run is submitted, "
            "so they need eval-data-file."
        )

    run = _wait_for_run(client, project_name, version, timeout, interval)
    verdict = run.get("verdict")
    if not verdict:
        raise GateError(
            f"Version {version!r} was submitted without thresholds or a "
            "baseline, so it has no verdict to gate on."
        )

    report = render_report(project_name, run, verdict)
    print(report)
    report_file = os.path.join(
        os.environ.get("RUNNER_TEMP") or ".", "futureagi-eval-gate.md"
    )
    with open(report_file, "w", encoding="utf-8") as handle:
        handle.write(report)
    _write_github_file("GITHUB_STEP_SUMMARY", report)
    _set_outputs(
        **{
            "verdict": verdict["status"],
            "passed": "true" if verdict["status"] != "fail" else "false",
            "evaluation-run-id": run.get("id", ""),
            "report-file": report_file,
        }
    )
    if _flag("GATE_COMMENT_ON_PR"):
        comment_on_pull_request(project_name, report)
    return verdict["status"]


def main():
    try:
        status = run_gate()
    except GateError as error:
        print(f"::error::{error}")
        return 1
    if status == "fail":
        if _env("GATE_FAIL_ON_VERDICT", "true").lower() == "false":
            print("::warning::The eval gate failed; fail-on-verdict is off.")
            return 0
        print("::error::The eval gate failed. See the report above.")
        return 1
    if status == "neutral":
        print("::notice::No thresholds were set, so the gate only reported.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
