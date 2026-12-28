import { isTestedByEnvironment } from "src/sections/common/agents/connectedAgentLabels";

const MAX_NAMED_BLOCKERS = 3;

const formatNames = (names, extraCount = 0) => {
  if (extraCount > 0) {
    return `${names.join(", ")} and ${extraCount} more`;
  }
  if (names.length === 1) return names[0];
  if (names.length === 2) return `${names[0]} and ${names[1]}`;
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
};

// The server keeps an agent anything still tests, even what its tab doesn't list;
// when blocking environment names are known, list them explicitly.
export const deleteBlockedReason = (agent, environments = null) => {
  if (!isTestedByEnvironment(agent)) return null;
  const listed = (Array.isArray(environments) ? environments : [])
    .map((env) => String(env?.name || "").trim())
    .filter(Boolean);
  const total = Math.max(agent.environmentCount || 0, listed.length);
  if (listed.length > 0) {
    const shown = listed.slice(0, MAX_NAMED_BLOCKERS);
    const remaining = Math.max(total - shown.length, 0);
    const plural = total > 1;
    return `Tested by ${formatNames(shown, remaining)}. Delete ${
      plural ? "those environments" : "that environment"
    } first.`;
  }
  const n = agent.environmentCount;
  if (!n) return "Still tested by an environment, so it can't be deleted.";
  return `Tested by ${n} environment${n === 1 ? "" : "s"}. Delete those environments first.`;
};
