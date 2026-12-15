import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const here = path.dirname(fileURLToPath(import.meta.url));

describe("CommandPalette group headings", () => {
  it("uses sentence-case group headings instead of uppercase textTransform", () => {
    const source = fs.readFileSync(
      path.resolve(here, "../CommandPalette.jsx"),
      "utf8",
    );
    expect(source).not.toMatch(/textTransform:\s*["']uppercase["']/);
  });
});
