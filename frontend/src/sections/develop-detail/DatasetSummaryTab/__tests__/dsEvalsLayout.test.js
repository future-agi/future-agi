import { describe, expect, it } from "vitest";
import { resolveColumns } from "src/sections/common/ux/oneview/columnLayout";
import {
  DS_EVALS_COLUMNS,
  DS_EVALS_SURFACE,
  dsEvalsMinWidth,
} from "../dsEvalsLayout";

describe("dataset Summary evals default layout (one view, A1-37)", () => {
  const resolved = resolveColumns(DS_EVALS_COLUMNS, {});
  const visible = resolved.filter((c) => !c.hidden).map((c) => c.id);

  it("opens on Eval · Pass rate · Scored · Errors · Failing rows", () => {
    expect(DS_EVALS_SURFACE).toBe("dsEvals");
    expect(visible).toEqual([
      "name",
      "passRate",
      "scored",
      "errors",
      "failing",
    ]);
  });

  it("offers no Mean or Distribution, which eval-stats never sends", () => {
    const ids = DS_EVALS_COLUMNS.map((c) => c.id);
    expect(ids).not.toContain("mean");
    expect(ids).not.toContain("dist");
    // A layout saved while they were offered still opens.
    const saved = resolveColumns(DS_EVALS_COLUMNS, {
      visible: { mean: true, dist: false },
      order: ["name", "mean", "dist", "errors"],
    });
    expect(saved.map((c) => c.id).sort()).toEqual([...ids].sort());
  });

  it("says that errored rows lower the pass rate", () => {
    // SQL_queries.py get_cells_pass_fail_rates: passed_count / COUNT(*).
    const errors = DS_EVALS_COLUMNS.find((c) => c.id === "errors");
    expect(errors.description).toMatch(/they count against the pass rate/);
  });

  it("keeps Version · Dir. · Judge vs human one click away (3 hidden)", () => {
    expect(resolved.filter((c) => c.hidden).map((c) => c.label)).toEqual([
      "Version",
      "Dir.",
      "Judge vs human",
    ]);
    expect(resolved.find((c) => c.id === "name").locked).toBe(true);
  });

  it("sizes the table to its visible columns (fits 1280 by default)", () => {
    expect(dsEvalsMinWidth(visible)).toBeLessThanOrEqual(900);
    const all = DS_EVALS_COLUMNS.map((c) => c.id);
    expect(dsEvalsMinWidth(all)).toBeGreaterThan(dsEvalsMinWidth(visible));
  });
});
