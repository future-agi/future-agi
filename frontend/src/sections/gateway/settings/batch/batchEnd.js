// What the gateway reports about where its batches are kept, and why a batch
// ended before all of its requests ran.

import { NOT_REPORTED } from "../gatewayReport";

const STORAGE = {
  memory: "In this gateway node's memory: a restart loses its batches",
  disk: "On this gateway's disk: finished batches survive a restart",
  redis: "In Redis: finished batches survive a restart of the gateway",
};

export const batchStorageText = (storage) =>
  STORAGE[storage] || storage || NOT_REPORTED;

// For a failed batch without a reason of its own.
export const ALL_FAILED =
  "Every request in it failed. The results below say why.";

const NOT_CONFIRMED =
  "The gateway stopped this batch because it could not confirm the access it was submitted with.";

const ENDED_BY_GATEWAY = {
  key_revoked:
    "The gateway stopped this batch because the API key it was submitted with was revoked, has expired or was removed.",
  owner_lost:
    "The gateway stopped while this batch ran. A request without a result may still have run. Submit it again only if you need its answer.",
  delegation_expired:
    "The gateway stopped this batch because the access it was submitted with expired.",
  delegation_grant_revoked:
    "The gateway stopped this batch because the access it was submitted with was withdrawn.",
  delegation_member_removed:
    "The gateway stopped this batch because the person who submitted it is no longer a member of the organization.",
  delegation_invalid: NOT_CONFIRMED,
  delegation_snapshot_unavailable: NOT_CONFIRMED,
  delegation_snapshot_stale: NOT_CONFIRMED,
};

// The gateway's reason (error_code) in words; "" when it gave none. A code
// that is not known here is shown as it is.
export const batchEndReason = (code) => {
  if (typeof code !== "string" || code === "") return "";
  return ENDED_BY_GATEWAY[code] || `The gateway gave the reason "${code}".`;
};
