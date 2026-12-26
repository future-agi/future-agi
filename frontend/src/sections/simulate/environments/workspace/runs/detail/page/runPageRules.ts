import { parseCredits } from "src/api/simulate-environments/runCost";
import type { RunIdentity } from "./runPage.types";

export const runLabelOf = (identity: RunIdentity | null): string =>
  identity?.fixRun
    ? `Check run ${identity.fixRun.label}`
    : identity
      ? `Run ${identity.ordinal}`
      : "This run";

/** What a re-run of this run starts from: its versions, split, seed and limit. */
export const rerunOptionsOf = (identity: RunIdentity | null) => ({
  initialPicks: {
    agent: identity?.pinnedAgentVersion?.id,
    environment: identity?.environmentVersion?.id,
    suite: identity?.suiteVersion?.id,
    split: identity?.split ?? undefined,
  },
  seed: identity?.seed ?? undefined,
  maxCredits: parseCredits(identity?.cost?.max_credits) ?? undefined,
});
