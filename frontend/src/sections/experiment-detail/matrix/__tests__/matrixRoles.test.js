// The Matrix header labelled the page candidate "New" when it was created
// after the baseline, while every other Compare runs surface calls it
// "Candidate". The Matrix now says "Candidate" too.
import { describe, expect, it } from "vitest";
import { matrixRoles } from "../matrixRoles";

const runsById = {
  base: { run_id: "base", created_at: "2026-01-01T00:00:00Z" },
  cand: { run_id: "cand", created_at: "2026-02-01T00:00:00Z" },
  older: { run_id: "older", created_at: "2025-12-01T00:00:00Z" },
};

describe("Matrix run roles", () => {
  it("labels a candidate created after the baseline as Candidate, not New", () => {
    const roles = matrixRoles({
      baselineId: "base",
      pinnedId: null,
      candId: "cand",
      runsById,
    });
    expect(roles.cand).toBe("Candidate");
    expect(Object.values(roles)).not.toContain("New");
  });

  it("labels a candidate created before the baseline as Candidate", () => {
    const roles = matrixRoles({
      baselineId: "base",
      pinnedId: null,
      candId: "older",
      runsById,
    });
    expect(roles.older).toBe("Candidate");
  });

  it("keeps Baseline · current on the pinned baseline and Baseline otherwise", () => {
    expect(
      matrixRoles({
        baselineId: "base",
        pinnedId: "base",
        candId: "cand",
        runsById,
      }).base,
    ).toBe("Baseline · current");
    expect(
      matrixRoles({
        baselineId: "base",
        pinnedId: "x",
        candId: "cand",
        runsById,
      }).base,
    ).toBe("Baseline");
  });

  it("never puts a role on the baseline twice or without a baseline", () => {
    expect(
      matrixRoles({
        baselineId: "base",
        pinnedId: null,
        candId: "base",
        runsById,
      }),
    ).toEqual({ base: "Baseline" });
    expect(
      matrixRoles({
        baselineId: null,
        pinnedId: null,
        candId: "cand",
        runsById,
      }),
    ).toEqual({});
  });
});
