"""Dispatch a private image release and wait for its verified image receipt.

The Error Feed worker runs this file directly. scripts/release-insights-agent.py
reuses it with its own Target: both private repos take a repository_dispatch
platform-release with {version, source_sha, request_id}, run it under the title
"<run_title> <version> <request_id>" and publish a platform/<version> release
whose body is the image receipt.
"""

import json
import os
import re
import subprocess
import time
from urllib.parse import quote


class Target:
    """One private image repository released for each stable platform version."""

    def __init__(self, *, repo: str, image: str, label: str, noun: str, run_title: str,
                 variable: str, ref_env: str, timeout_message: str,
                 receipt_shas: tuple[str, ...] = ()):
        self.repo = repo
        self.image = image
        self.label = label  # sentence start: "Worker build failure"
        self.noun = noun  # mid-sentence: "no verified worker image"
        self.run_title = run_title  # the release workflow's run-name prefix
        self.variable = variable  # repository variable holding the source ref
        self.ref_env = ref_env  # environment variable the job passes it in
        self.timeout_message = timeout_message
        self.receipt_shas = receipt_shas  # extra receipt fields that must be 40-hex


WORKER = Target(
    repo="future-agi/omega-error-feed-worker",
    image="futureagi/omega-error-feed-worker",
    label="Worker",
    noun="worker",
    run_title="worker-release",
    variable="OMEGA_WORKER_RELEASE_REF",
    ref_env="WORKER_RELEASE_REF",
    timeout_message="Worker release timed out; no deployment bump allowed. Inspect the worker run before retrying.",
)
REPO = WORKER.repo
IMAGE = WORKER.image


def api(path: str, payload: dict | None = None, *, missing_ok: bool = False, target: Target = WORKER):
    args = ["gh", "api", f"repos/{target.repo}/{path}"]
    if payload is not None:
        args += ["--method", "POST", "--input", "-"]
    result = subprocess.run(args, input=json.dumps(payload) if payload else None,
                            text=True, capture_output=True, timeout=60)
    if result.returncode:
        if missing_ok and "(HTTP 404)" in result.stderr:
            return None
        raise RuntimeError(f"{target.label} GitHub API request failed: {path}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def validate_receipt(release: dict, version: str, source_sha: str | None = None, *,
                     target: Target = WORKER) -> dict:
    receipt = json.loads(release["body"])
    if (release.get("draft") or release.get("prerelease")
            or release.get("tag_name") != f"platform/{version}"
            or receipt.get("schema_version") != 1
            or receipt.get("version") != version
            or receipt.get("image") != f"{target.image}:{version}"
            or not re.fullmatch(r"[a-f0-9]{40}", receipt.get("source_sha", ""))
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", receipt.get("digest", ""))
            or any(not re.fullmatch(r"[a-f0-9]{40}", str(receipt.get(field, "")))
                   for field in target.receipt_shas)
            or (source_sha and receipt["source_sha"] != source_sha)):
        raise ValueError(f"Invalid or mismatched {target.noun} image receipt")
    return receipt


def release_image(version: str, *, retry_only: bool, source_ref: str, request_id: str,
                  target: Target = WORKER, timeout_seconds: int = 2400) -> dict:
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Expected a stable platform version")
    path = f"releases/tags/{quote('platform/' + version, safe='')}"
    existing = api(path, missing_ok=True, target=target)
    if existing:
        return validate_receipt(existing, version, target=target)
    if retry_only:
        raise RuntimeError(f"No verified {target.noun} image exists; complete its release before retrying the deployment bump")
    if not source_ref or not re.fullmatch(r"[0-9]+-[0-9]+", request_id):
        raise ValueError(f"Set {target.variable} and provide a valid run-attempt request ID")
    source_sha = api(f"commits/{quote(source_ref, safe='')}", target=target)["sha"]
    if not re.fullmatch(r"[a-f0-9]{40}", source_sha):
        raise ValueError(f"Invalid resolved {target.noun} commit")
    api("dispatches", {"event_type": "platform-release", "client_payload": {
        "version": version, "source_sha": source_sha, "request_id": request_id}}, target=target)
    title = f"{target.run_title} {version} {request_id}"
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        runs = api("actions/workflows/release-image.yml/runs?event=repository_dispatch&per_page=100",
                   target=target)
        matching = [run for run in runs["workflow_runs"] if run["display_title"] == title]
        if matching:
            run = max(matching, key=lambda item: item["id"])
            if run["status"] == "completed":
                if run["conclusion"] != "success":
                    raise RuntimeError(f"{target.label} build {run['conclusion']}: {run['html_url']}")
                return validate_receipt(api(path, target=target), version, source_sha, target=target)
        print(f"Waiting for {target.noun} release {version} ({source_sha})", flush=True)
        time.sleep(15)
    raise TimeoutError(target.timeout_message)


def release_worker(version: str, *, retry_only: bool, source_ref: str,
                   request_id: str, timeout_seconds: int = 2400) -> dict:
    return release_image(version, retry_only=retry_only, source_ref=source_ref,
                         request_id=request_id, target=WORKER, timeout_seconds=timeout_seconds)


def main(target: Target = WORKER) -> None:
    result = release_image(os.environ["VERSION"],
                           retry_only=os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch",
                           source_ref=os.environ.get(target.ref_env, ""),
                           request_id=os.environ["RELEASE_REQUEST_ID"],
                           target=target)
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"digest={result['digest']}\nsource_sha={result['source_sha']}\n")
    print(f"Verified {result['image']}@{result['digest']} from {result['source_sha']}")


if __name__ == "__main__":
    main(WORKER)
