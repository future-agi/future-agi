import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// main.jsx must move ?aws_link_code out of the address bar before any
// telemetry SDK reads the URL. Sentry's browser tracing and PostHog's
// autocapture both record the page address when they initialise.
const main = readFileSync("src/main.jsx", "utf8");

// Index of a statement that starts a line, i.e. runs at module evaluation.
const topLevel = (statement: string) => {
  const match = new RegExp(
    `^${statement.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`,
    "m",
  ).exec(main);
  return match ? match.index : -1;
};

describe("marketplace link code at startup", () => {
  const capture = topLevel("captureAwsMarketplaceLinkCode();");

  it("is imported statically from the link module", () => {
    expect(main).toMatch(
      /^import \{ captureAwsMarketplaceLinkCode \} from "\.\/auth\/aws-marketplace-link";$/m,
    );
    expect(capture).toBeGreaterThan(-1);
  });

  it.each([
    ["Sentry", "Sentry.init({"],
    ["PostHog", "initPostHog();"],
    ["the React app", "root.render("],
  ])("runs before %s starts", (_name, statement) => {
    const later = topLevel(statement);
    expect(later).toBeGreaterThan(-1);
    expect(capture).toBeLessThan(later);
  });
});
