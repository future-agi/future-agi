import { fileURLToPath } from "node:url";
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

describe("Logs time range (g24d)", () => {
  it("does not wrap the options in a tooltip that covers them", () => {
    const src = fs.readFileSync(
      path.join(
        path.dirname(fileURLToPath(import.meta.url)),
        "RequestExplorerSection.jsx",
      ),
      "utf8",
    );
    expect(src).not.toMatch(/title="Applies a fixed time window ending now"/);
  });
});
