from temporalio import activity

from tfc.temporal.tests.replay.other.harness import Case


@activity.defn(name="webhooks_ensure_dispatchers")
async def ensure() -> list:
    return [0, 1]


@activity.defn(name="webhooks_health_pass")
async def health() -> dict:
    return {"checked": 2}


@activity.defn(name="webhooks_retention_pass")
async def retention() -> dict:
    return {"purged": 0}


CASES = [
    Case(
        "webhooks-health",
        ("webhooks.temporal.workflows", "WebhooksHealthWorkflow"),
        activities=[ensure, health],
    ),
    Case(
        "webhooks-retention",
        ("webhooks.temporal.workflows", "WebhooksRetentionWorkflow"),
        activities=[retention],
    ),
]
