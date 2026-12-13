import { fileURLToPath } from "node:url";
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

describe("revoke confirm copy (g24d)", () => {
  it("is one sentence that says it cannot be undone and keeps the audit wording", () => {
    const src = fs.readFileSync(
      path.join(
        path.dirname(fileURLToPath(import.meta.url)),
        "KeyManagementSection.jsx",
      ),
      "utf8",
    );
    const m = src.match(/message="(Apps using this key stop working[^"]*)"/);
    expect(m).not.toBeNull();
    expect(m[1]).toMatch(/cannot be undone/);
    expect(m[1].match(/\.\s/g)).toBeNull();
    expect(m[1].match(/\./g)).toHaveLength(1);
  });
});
