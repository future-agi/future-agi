import fs from "node:fs";
import { describe, expect, it } from "vitest";

const read = (p) => fs.readFileSync(new URL(p, import.meta.url), "utf8");

describe("r5g2b: no Retry wording in overview and custom properties", () => {
  it.each([
    "../GatewayOverviewPage.jsx",
    "../../custom-properties/CustomPropertySection.jsx",
    "../../custom-properties/TestMetadataDialog.jsx",
  ])("%s has no Retry copy", (p) => {
    const src = read(p);
    expect(src).not.toMatch(
      />\s*Retry|"Retry|Retrying|Choose Retry|Retry the|Retry deployment/,
    );
  });
});
