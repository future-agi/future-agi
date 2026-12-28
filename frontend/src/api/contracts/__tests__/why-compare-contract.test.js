/**
 * Contract tests for the generated comparison response schema.
 *
 * Each "also moved" row carries both groups' values. A group with no root
 * span in the window has no mean latency, so the API sends null for that
 * side while the other side keeps its number. The generated client must
 * accept that row.
 *
 * This file lives outside src/generated/ because codegen replaces that tree.
 */
import { describe, expect, it } from "vitest";
import { TracerWhyCompareCreateResponse } from "src/generated/api-contracts/api.zod";

const side = { value: 0.12, n: 40, items: 40, ci: 0.03 };

const response = (alsoMoved) => ({
  status: true,
  result: {
    without: side,
    with: { ...side, value: 0.2 },
    effect: 0.08,
    p: 0.01,
    share: 0.6,
    later_share: 0.7,
    balance: { dimension: [], balanced: true },
    reweighted_effect: 0.08,
    also_moved: alsoMoved,
    days: 3,
    unit: "trace",
    skipped_session_rows: 0,
    interaction_grid: null,
    sides: null,
  },
});

const latency = (withValue, withoutValue) => ({
  metric: "mean_latency",
  label: "Mean latency",
  unit: "ms",
  with: withValue,
  without: withoutValue,
});

describe("generated comparison response", () => {
  it("accepts a latency row whose changed group has no root span", () => {
    const parsed = TracerWhyCompareCreateResponse.parse(
      response([latency(null, 820)]),
    );
    expect(parsed.result.also_moved[0].with).toBeNull();
    expect(parsed.result.also_moved[0].without).toBe(820);
  });

  it("accepts a latency row whose control group has no root span", () => {
    const parsed = TracerWhyCompareCreateResponse.parse(
      response([latency(640, null)]),
    );
    expect(parsed.result.also_moved[0].with).toBe(640);
    expect(parsed.result.also_moved[0].without).toBeNull();
  });

  it("still rejects a latency that is not a number", () => {
    expect(
      TracerWhyCompareCreateResponse.safeParse(response([latency("820", 640)]))
        .success,
    ).toBe(false);
  });
});
