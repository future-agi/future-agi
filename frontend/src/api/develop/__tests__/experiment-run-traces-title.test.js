import { describe, expect, it } from "vitest";

import { runTitle } from "../experiment-run-traces";

// A "Your code" run is created by the generated runner with metadata
// {runner, label} and no name; the panel title shows that label beside "#1".
describe("run panel title", () => {
  it("shows a Your code run's uploaded label beside its number", () => {
    expect(
      runTitle({
        id: "run-1",
        ordinal: 1,
        metadata: { runner: "python", label: "nightly smoke" },
      }),
    ).toBe("#1 nightly smoke");
  });

  it("prefers the run's name over its label", () => {
    expect(
      runTitle({
        id: "run-1",
        ordinal: 1,
        metadata: { name: "baseline", label: "nightly smoke" },
      }),
    ).toBe("#1 baseline");
  });

  it("keeps the number alone when the run has neither", () => {
    expect(runTitle({ id: "run-1", ordinal: 1, metadata: {} })).toBe("#1");
  });
});
