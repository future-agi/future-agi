import { describe, expect, it } from "vitest";

import { ROUTING_STRATEGY_OPTIONS } from "./routing";

describe("Routing strategy names", () => {
  it("are in sentence case", () => {
    expect(ROUTING_STRATEGY_OPTIONS.map((o) => o.label)).toEqual([
      "Round robin",
      "Weighted",
      "Least latency",
      "Cost optimized",
    ]);
  });
});
