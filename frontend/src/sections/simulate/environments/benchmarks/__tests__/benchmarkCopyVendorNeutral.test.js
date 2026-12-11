import { describe, expect, it } from "vitest";

import { ACTIVE_BENCHMARK_JOB_STATUSES } from "src/api/harness/publicBenchmarks.adapters";
import {
  BENCHMARK_COPY,
  VERIFICATION_MODE_DESCRIPTIONS,
  benchmarkJobStatusLabelOf,
  lockProgressCopyOf,
  parityProgressCopyOf,
} from "../benchmarkCopy";

// TH-14220: status lines, alerts and descriptions say what the step does,
// never which infrastructure vendor runs it.
const VENDOR_NAMES =
  /\b(e2b|daytona|modal|fireworks|together|openrouter|bedrock)\b/i;

describe("benchmark import copy", () => {
  it.each(
    Object.entries({ ...BENCHMARK_COPY, ...VERIFICATION_MODE_DESCRIPTIONS }),
  )("%s names no infrastructure vendor", (_key, text) => {
    const rendered = typeof text === "function" ? text("Example") : text;
    expect(String(rendered)).not.toMatch(VENDOR_NAMES);
  });

  it("treats waiting_for_capacity as an active queued benchmark job state", () => {
    expect(ACTIVE_BENCHMARK_JOB_STATUSES.has("waiting_for_capacity")).toBe(
      true,
    );
    expect(benchmarkJobStatusLabelOf("waiting_for_capacity")).toBe(
      "Waiting for capacity",
    );
    expect(parityProgressCopyOf("waiting_for_capacity")).toBe(
      BENCHMARK_COPY.parityQueuedE2B,
    );
    expect(lockProgressCopyOf("waiting_for_capacity")).toBe(
      BENCHMARK_COPY.lockQueuedE2B,
    );
  });
});
