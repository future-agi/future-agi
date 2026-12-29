// Studio fabridge 61d67e4d: packages/studio-protocol/openapi/omega-embed-1.json.
// Hash raw bytes, never parsed/re-serialized JSON: whitespace is contractual.
import { Buffer } from "node:buffer";
import { createHash } from "node:crypto";
import { describe, expect, it } from "vitest";

import fixtureBytes from "../omega-embed-1.json?raw";

const CANONICAL_SHA256 =
  "4112bdc84a1f87cd7ea97c20a6bfeb59d0bdf2bedca0225dec61e97753f165e7";
const matchesCanonical = (bytes) =>
  createHash("sha256").update(bytes).digest("hex") === CANONICAL_SHA256;

const bytes = Buffer.from(fixtureBytes, "utf8");

describe("canonical omega-embed/1 fixture", () => {
  it("pins all 4172 bytes to the Studio fabridge SHA-256", () => {
    expect(bytes.length).toBe(4172);
    expect(matchesCanonical(bytes)).toBe(true);
  });

  it("rejects a one-byte change even when the JSON means the same thing", () => {
    const changed = Buffer.from(bytes);
    // Replace the first indentation space with a tab: still valid JSON.
    const offset = changed.indexOf(0x20);
    expect(offset).toBeGreaterThan(-1);
    changed[offset] = 0x09;
    expect(changed.length).toBe(bytes.length);
    expect(JSON.parse(changed.toString("utf8"))).toEqual(
      JSON.parse(bytes.toString("utf8")),
    );
    expect(matchesCanonical(changed)).toBe(false);
    expect(matchesCanonical(bytes)).toBe(true); // original was not mutated
  });
});
