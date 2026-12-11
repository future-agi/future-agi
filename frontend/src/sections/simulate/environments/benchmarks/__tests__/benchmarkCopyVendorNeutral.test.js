import { describe, expect, it } from "vitest";

import {
  BENCHMARK_COPY,
  VERIFICATION_MODE_DESCRIPTIONS,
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
});
