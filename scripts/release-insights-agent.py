"""Dispatch the private Insights agent release and wait for its verified image receipt.

The dispatch, wait and receipt checks are scripts/release-error-feed-worker.py
with the agent's Target: omega-insights-agent's release-image.yml takes the same
repository_dispatch platform-release, runs as "insights-release <version>
<request_id>" and publishes a platform/<version> release whose receipt also
carries tooling_sha.

`region <agent-type> <image-type> <enabled>` is bump-deployment's per-region
decision, from yq reads of one values file and the verified INSIGHTS_DIGEST /
INSIGHTS_SOURCE_SHA the release job published (empty when it failed or timed
out). bump-deployment runs it only while vars.INSIGHTS_AGENT_RELEASE_REF is
set. It prints pin, warn or skip, and exits 1 when a region enables the agent
and no verified agent image exists (the owner opted in by setting the
variable, so the bump fails rather than moving that region's backend past an
agent that was not built) or on malformed input.
"""

import importlib.util
import os
import re
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "platform_image_release", Path(__file__).with_name("release-error-feed-worker.py"))
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)

AGENT = core.Target(
    repo="future-agi/omega-insights-agent",
    image="futureagi/omega-insights-agent",
    label="Insights agent",
    noun="Insights agent",
    run_title="insights-release",
    variable="INSIGHTS_AGENT_RELEASE_REF",
    ref_env="INSIGHTS_AGENT_RELEASE_REF",
    timeout_message=("Insights agent release timed out; no agent image is pinned, and a region "
                     "that enables the agent is not bumped. Inspect the agent run before retrying."),
    receipt_shas=("tooling_sha",),
)
REPO = AGENT.repo
IMAGE = AGENT.image


def validate_receipt(release: dict, version: str, source_sha: str | None = None) -> dict:
    return core.validate_receipt(release, version, source_sha, target=AGENT)


def release_agent(version: str, *, retry_only: bool, source_ref: str,
                  request_id: str, timeout_seconds: int = 2400) -> dict:
    return core.release_image(version, retry_only=retry_only, source_ref=source_ref,
                              request_id=request_id, target=AGENT, timeout_seconds=timeout_seconds)


def region_action(agent_type: str, image_type: str, enabled: str, digest: str, source_sha: str) -> str:
    """What bump-deployment does with one region's insightsAgent block.

    agent_type and image_type are `yq '... | tag'` of .insightsAgent and
    .insightsAgent.image; enabled is `yq '.insightsAgent.enabled'`. Returns
    "skip" (no insightsAgent block), "pin" (a verified image exists) or
    "warn" (the region disables the agent and no verified image exists).
    Raises ValueError when the region enables the agent and no verified image
    exists (the agent release failed or timed out), and on malformed input.
    """
    if agent_type == "!!null":
        return "skip"  # no insightsAgent block in this region
    if agent_type != "!!map":
        raise ValueError(f"insightsAgent is {agent_type or 'unreadable'}, not a mapping")
    if enabled not in ("true", "false"):
        raise ValueError(f"insightsAgent.enabled is {enabled or 'unreadable'}, not true or false")
    verified = bool(re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
                    and re.fullmatch(r"[a-f0-9]{40}", source_sha))
    if (digest or source_sha) and not verified:
        raise ValueError("the Insights agent release published a malformed digest or commit")
    if image_type != "!!map":
        if enabled == "true":
            raise ValueError("the agent is enabled but insightsAgent.image is not a mapping")
        return "warn"
    if verified:
        return "pin"
    if enabled == "true":
        raise ValueError("the agent is enabled but no verified agent image exists")
    return "warn"


def region_main(args: list[str]) -> int:
    if len(args) != 3:
        print("usage: release-insights-agent.py region <agent-type> <image-type> <enabled>", file=sys.stderr)
        return 2
    try:
        action = region_action(*args, os.environ.get("INSIGHTS_DIGEST", ""),
                               os.environ.get("INSIGHTS_SOURCE_SHA", ""))
    except ValueError as error:
        print(f"Refusing to bump: {error}", file=sys.stderr)
        return 1
    print(action)
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["region"]:
        sys.exit(region_main(sys.argv[2:]))
    core.main(AGENT)
