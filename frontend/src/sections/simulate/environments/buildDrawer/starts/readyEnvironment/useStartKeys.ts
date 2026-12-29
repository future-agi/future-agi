import { useState } from "react";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import type { StartMode } from "./readyWorldRequests";
import type { ToolPairing } from "./readyWorld.types";

type Choice = readonly [
  versionId: string | null,
  suiteId: string,
  pairing: ToolPairing | null,
];

const newKeys = (): Record<StartMode, string> => ({
  review: harnessIdempotencyKey(),
  run: harnessIdempotencyKey(),
});

/**
 * One key per choice, so a retried click cannot start a second adaptation.
 * A conflicting key takes a new one; a lost response reuses the original.
 */
export function useStartKeys(...choice: Choice) {
  const [held, setHeld] = useState(() => ({ choice, keys: newKeys() }));
  let current = held;
  if (choice.some((part, i) => part !== held.choice[i])) {
    current = { choice, keys: newKeys() };
    setHeld(current);
  }
  return {
    keys: current.keys,
    renewKeys: () => setHeld((was) => ({ ...was, keys: newKeys() })),
  };
}
