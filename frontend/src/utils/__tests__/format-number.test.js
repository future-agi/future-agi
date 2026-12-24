import { describe, it, expect } from "vitest";
import { fUsage, formatUsageUnit } from "../format-number";

describe("formatUsageUnit and fUsage", () => {
  it("normalizes technical units to clean human-readable labels", () => {
    expect(fUsage(0, "vCPU-hours")).toBe("0 vCPU-hr");
    expect(fUsage(10, "vCPU-hours")).toBe("10 vCPU-hr");
    expect(fUsage(2.5, "GiB-hours")).toBe("2.5 GiB-hr");
    expect(fUsage(0, "GB")).toBe("0 GB");
    expect(fUsage(1, "GB")).toBe("1 GB");
    expect(fUsage(0, "USD")).toBe("0 USD");
  });

  it("applies proper singular and plural forms for countable units", () => {
    expect(fUsage(1, "GB-months")).toBe("1 GB-month");
    expect(fUsage(0, "GB-month")).toBe("0 GB-months");
    expect(fUsage(3, "GB-month")).toBe("3 GB-months");
    expect(fUsage(1, "calls")).toBe("1 call");
    expect(fUsage(0, "call")).toBe("0 calls");
    expect(fUsage(2, "call")).toBe("2 calls");
    expect(fUsage(1, "runs")).toBe("1 run");
    expect(fUsage(5, "run")).toBe("5 runs");
    expect(fUsage(1, "events")).toBe("1 event");
    expect(fUsage(1500, "events")).toBe("1.5K events");
    expect(formatUsageUnit("vCPU-hours", 1)).toBe("vCPU-hr");
    expect(formatUsageUnit("vcpu_hour", 10)).toBe("vCPU-hr");
    expect(formatUsageUnit("gib_hour", 20)).toBe("GiB-hr");
  });
});
