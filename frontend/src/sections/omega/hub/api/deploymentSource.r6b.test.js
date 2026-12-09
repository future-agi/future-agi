// Words (A2): the message the Hub source gate shows says "Try again".
import { readFileSync } from "node:fs";
import { join } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

describe("Hub source messages", () => {
  it("say Try again, never Retry", () => {
    const source = readFileSync(
      join(process.cwd(), "src/sections/omega/hub/api/deploymentSource.js"),
      "utf8",
    );
    const strings = source.match(/"[^"\n]*"/g) || [];
    expect(strings.filter((s) => /\bRetry\b/.test(s))).toEqual([]);
    expect(source).toContain(
      "The pinned Hub version changed during download. Try again or upload manually.",
    );
  });
});
