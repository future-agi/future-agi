"""CI-only witnesses for migration 0093 on an empty Distributed install."""

import asyncio
import os
import sys

# Independent expected contract, not imported from the implementation under test.
NAMES = ("EvalTaskOrgId", "EvalTaskProjectId", "EvalTaskRunType", "EvalTaskStatus")
REGISTERED = "Registered Temporal search attributes: " + ", ".join(NAMES)
APPLY = "Applying tracer.0093_register_eval_task_search_attributes..."


def registered_during_migrate(lines):
    hits = 0
    rejected = False
    for line in lines:
        # Django can write its Applying prefix without a newline. Consume all
        # input, including after a hit: later contradictory output must fail.
        line = line.strip().removeprefix(APPLY).strip()
        hits += line == REGISTERED
        rejected |= line.startswith("Temporal search attributes already registered:")
        rejected |= line.lower().endswith(
            ("skipping temporal search-attribute registration.", "skipping search-attribute registration.")
        )
    return hits == 1 and not rejected


def keyword_types(attributes, keyword):
    return all(attributes.get(name) == keyword for name in NAMES)


async def check_live_types():
    from temporalio.api.enums.v1 import IndexedValueType
    from temporalio.api.operatorservice.v1 import ListSearchAttributesRequest
    from temporalio.client import Client

    # Read the backend's own config. Never fall back to the PeerDB service or
    # the SDK's default namespace if the app configuration is absent.
    host = os.environ.get("TEMPORAL_HOST")
    namespace = os.environ.get("TEMPORAL_NAMESPACE")
    if host != "temporal:7233" or not namespace:
        return False
    client = await Client.connect(host, namespace=namespace)
    response = await client.operator_service.list_search_attributes(
        ListSearchAttributesRequest(namespace=namespace)
    )
    return keyword_types(response.custom_attributes, IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD)


if __name__ == "__main__":
    if sys.argv[1:] == ["migration"]:
        if not registered_during_migrate(sys.stdin):
            sys.exit("Missing or contradictory fresh 0093 registration evidence")
        print("0093 registered the four eval-task search attributes")
    elif sys.argv[1:] == ["types"]:
        if not asyncio.run(asyncio.wait_for(check_live_types(), timeout=20)):
            sys.exit("App Temporal namespace did not confirm four Keyword attributes")
        print("App Temporal namespace confirmed all four Keyword types")
    else:
        sys.exit("Expected migration or types")
