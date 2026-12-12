import { describe, expect, it } from "vitest";

import {
  NO_VALUE,
  formatErrorRate,
  formatErrors,
  formatEstimatedSpend,
  formatLatency,
  formatRuns,
  linkedProjectId,
  windowLabel,
  windowPhrase,
} from "../lib/runMetrics";

describe("run metrics display", () => {
  it("names each window", () => {
    expect(windowLabel("24h")).toBe("24 h");
    expect(windowLabel("7d")).toBe("7 d");
    expect(windowLabel("30d")).toBe("30 d");
    expect(windowPhrase("24h")).toBe("the last 24 hours");
    expect(windowPhrase("7d")).toBe("the last 7 days");
    expect(windowPhrase("30d")).toBe("the last 30 days");
  });

  it("counts runs with grouping and keeps 0 as 0", () => {
    expect(formatRuns(0)).toBe("0");
    expect(formatRuns(12345)).toBe("12,345");
    expect(formatRuns(null)).toBe(NO_VALUE);
    expect(NO_VALUE).toBe("—");
  });

  it("reads the error rate as a percentage, or nothing without runs", () => {
    expect(formatErrorRate(0.03125)).toBe("3.1%");
    expect(formatErrorRate(0)).toBe("0%");
    expect(formatErrorRate(1)).toBe("100%");
    expect(formatErrorRate(null)).toBe(NO_VALUE);
  });

  it("puts errors and their rate together", () => {
    expect(formatErrors(4, 0.03125)).toBe("4 (3.1%)");
    expect(formatErrors(0, null)).toBe("0");
    expect(formatErrors(null, null)).toBe(NO_VALUE);
  });

  it("labels the estimated spend as an estimate", () => {
    expect(
      formatEstimatedSpend({ estimated_usd: 1.23, source: "traces" }),
    ).toBe("$1.23 est.");
    expect(formatEstimatedSpend({ estimated_usd: 0.004 })).toBe("<$0.01 est.");
    expect(formatEstimatedSpend({ estimated_usd: 0 })).toBe("$0.00 est.");
    expect(formatEstimatedSpend({ estimated_usd: 1234.5 })).toBe(
      "$1,234.50 est.",
    );
    expect(formatEstimatedSpend(null)).toBe(NO_VALUE);
  });

  it("reads latency in ms under a second and in s above", () => {
    expect(formatLatency(840)).toBe("840 ms");
    expect(formatLatency(2310)).toBe("2.31 s");
    expect(formatLatency(null)).toBe(NO_VALUE);
    expect(formatLatency(undefined)).toBe(NO_VALUE);
  });

  it("finds the linked Observe project of a deployment, if any", () => {
    expect(
      linkedProjectId({ observe: { link: "linked", projectId: "p1" } }),
    ).toBe("p1");
    expect(
      linkedProjectId({ observe: { link: "pending", projectId: "p1" } }),
    ).toBe(null);
    expect(linkedProjectId({ observe: { link: "linked" } })).toBe(null);
    expect(linkedProjectId({ observe: null })).toBe(null);
    expect(linkedProjectId({})).toBe(null);
  });
});
