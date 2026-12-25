import { describe, expect, it } from "vitest";

import { FIX_LAYER_OPTIONS } from "../ErrorFeedFilters";

describe("ErrorFeedFilters fix layer options", () => {
  it("offers every fix layer stored by severity grading", () => {
    const values = FIX_LAYER_OPTIONS.map((opt) => opt.value).filter(Boolean);
    expect(values).toEqual([
      "Prompt",
      "Tools",
      "Orchestration",
      "Guardrails",
      "Data",
      "Memory",
    ]);
  });
});
