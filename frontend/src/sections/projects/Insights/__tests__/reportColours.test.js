import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  CATEGORY_PALETTE,
  buildColorOrder,
  colorFor,
  railSegments,
  resultTops,
} from "../insightsDistribution";
import { useReportModel } from "../reportContext";

const run = (id, createdAt, tops) => ({
  id,
  created_at: createdAt,
  status: "completed",
  distribution: tops.map(([category_id, name, count]) => ({
    category_id,
    name,
    count,
    share: 0,
    status: "active",
  })),
});

// A run as the report page reads it, with its categories.
const opened = (summary) => ({
  id: summary.id,
  status: "completed",
  result: {
    categories: summary.distribution.map((d) => ({
      id: d.category_id,
      name: d.name,
      level: 1,
      parent_id: null,
      status: d.status,
      stats: { count: d.count },
    })),
  },
});

// The latest run ranks the categories the other way round from the oldest.
const oldest = run("r1", "2026-10-01T09:00:00Z", [
  ["refunds", "Refunds", 40],
  ["shipping", "Shipping", 25],
  ["sizing", "Sizing", 10],
]);
const latest = run("r2", "2026-10-08T09:00:00Z", [
  ["sizing", "Sizing", 45],
  ["shipping", "Shipping", 30],
  ["refunds", "Refunds", 5],
]);

// The report as the rail lists it (latest run only) and as its page reads
// it (every run, newest first).
const listed = (taxonomy) => ({
  id: "c1",
  name: "Topics",
  taxonomy,
  latest_run: latest,
});
const full = (taxonomy) => ({ ...listed(taxonomy), runs: [latest, oldest] });

const railColours = (config) =>
  Object.fromEntries(railSegments(config).map((s) => [s.id, s.color]));

const reportColours = (config, open, ids) => {
  const { result } = renderHook(() => useReportModel(config, open));
  return Object.fromEntries(ids.map((id) => [id, result.current.colorOf(id)]));
};

describe("rail card and report colours", () => {
  it("match for a report with no saved categories", () => {
    const rail = railColours(listed({}));
    const ids = Object.keys(rail);
    expect(ids).toEqual(["sizing", "shipping", "refunds"]);
    expect(new Set(Object.values(rail)).size).toBe(3);
    expect(rail.sizing).toBe(CATEGORY_PALETTE.light[0]);
    const config = full({});
    // The latest run, and an older one opened from the trend, both agree.
    expect(reportColours(config, opened(latest), ids)).toEqual(rail);
    expect(reportColours(config, opened(oldest), ids)).toEqual(rail);
  });

  it.each(["pending", "failed"])(
    "keeps the open historical report's swatches when a rerun is %s",
    (status) => {
      const config = full({});
      const open = opened(oldest);
      const { result, rerender } = renderHook(
        ({ current }) => useReportModel(current, open),
        { initialProps: { current: config } },
      );
      const colours = () =>
        open.result.categories.map(({ id }) => result.current.colorOf(id));
      const before = colours();
      const next = {
        ...run("r3", "2026-10-15T09:00:00Z", [["partial", "Partial", 60]]),
        status,
      };
      rerender({
        current: { ...config, latest_run: next, runs: [next, ...config.runs] },
      });
      expect(colours()).toEqual(before);
    },
  );

  it("are unchanged for a report with saved categories", () => {
    const taxonomy = {
      tops: [
        { id: "refunds", name: "Refunds" },
        { id: "shipping", name: "Shipping" },
        { id: "sizing", name: "Sizing" },
      ],
    };
    const rail = railColours(listed(taxonomy));
    const ids = Object.keys(rail);
    const railBefore = buildColorOrder({ taxonomy, runs: [latest] });
    ids.forEach((id) => expect(rail[id]).toBe(colorFor(id, railBefore)));
    expect(rail).toEqual({
      refunds: CATEGORY_PALETTE.light[0],
      shipping: CATEGORY_PALETTE.light[1],
      sizing: CATEGORY_PALETTE.light[2],
    });

    const config = full(taxonomy);
    const open = opened(latest);
    const reportBefore = buildColorOrder({
      taxonomy,
      runs: config.runs,
      extra: resultTops(open.result.categories),
    });
    const report = reportColours(config, open, ids);
    ids.forEach((id) => expect(report[id]).toBe(colorFor(id, reportBefore)));
    expect(report).toEqual(rail);
  });
});
