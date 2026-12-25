// INSTALLATION.md "Tool approvals on Standalone": how the person who runs the
// deployment gives the gateway a Redis of its own.
export const APPROVAL_STORE_DOCS_URL =
  "https://github.com/future-agi/future-agi/blob/dev/INSTALLATION.md#tool-approvals-on-standalone";

// Word for word what the server answers when it refuses to switch approvals on
// (agentcc/services/approval_store.py keeps the same words; change both
// together).
export const NO_APPROVAL_STORE =
  "Approvals can't be turned on until whoever runs this deployment gives the gateway a Redis of its own that saves to disk.";

// Why the Approvals tab has no list on such a gateway, word for word as the
// server sends it (agentcc/views/mcp_approvals.py keeps the same words; change
// both together).
export const NO_STORE_UNAVAILABLE =
  "Approvals need Redis, and this deployment's gateway has none. If you run this deployment, give the gateway a Redis of its own that saves to disk (AGENTCC_REDIS_ADDRESS and AGENTCC_REDIS_PASSWORD). The gateway then keeps uploaded files in it too. Files from before are not copied, so download the ones you still need first.";

// What an approval rule does on such a gateway.
export const CALLS_REFUSED =
  "Every call that needs approval is refused now, because the gateway has no Redis to keep approvals in.";

// The gateway says it has no store for approvals: every call that needs one is
// refused and nobody can approve it. A status that is loading, failed or does
// not say (an older gateway, or one that is down) is not that.
export function approvalStoreMissing(status) {
  return (
    !status?.isError &&
    !status?.isLoading &&
    status?.data?.features?.approval_store === false
  );
}
