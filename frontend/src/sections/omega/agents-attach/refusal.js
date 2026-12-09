// The refusal reader lives in shared/refusal.js; re-exported here so the
// Observe header reads it without loading the Omega transport.
import { plainObject, refusalOf } from "src/sections/omega/shared/refusal";

export {
  plainObject,
  rawRefusalOf,
  refusalAgentId,
  refusalApprovalId,
  refusalOf,
} from "src/sections/omega/shared/refusal";

const DEPLOYMENT_ID_IN_TEXT = /\b(dep-[0-9a-f]{16})\b/;

/** The explicit deployment id carried on an error's detail bag, or null. */
export function rawRefusalDeploymentId(error) {
  const bags = [
    plainObject(error?.details),
    plainObject(error?.detail),
    plainObject(error),
  ];
  for (const bag of bags) {
    for (const field of ["deploymentId", "deployment"]) {
      const value = bag?.[field];
      if (typeof value === "string" && value.trim()) return value.trim();
    }
  }
  return null;
}

/** The deployment id a refusal names (environment_derived), or null. */
export function refusalDeploymentId(error) {
  const direct = rawRefusalDeploymentId(error);
  if (direct) return direct;
  const refusal = refusalOf(error);
  for (const text of [refusal?.next, refusal?.cause]) {
    const match =
      typeof text === "string" ? text.match(DEPLOYMENT_ID_IN_TEXT) : null;
    if (match) return match[1];
  }
  return null;
}
