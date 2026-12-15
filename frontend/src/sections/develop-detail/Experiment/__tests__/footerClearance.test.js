import { describe, expect, it } from "vitest";
import { footerClearance } from "../footerClearance";

describe("footerClearance", () => {
  it("is the footer height plus 16 px", () => {
    expect(footerClearance(96)).toBe(112);
    expect(footerClearance(148.4)).toBe(164);
  });
  it("keeps 16 px of room before the footer has been measured", () => {
    expect(footerClearance(0)).toBe(16);
    expect(footerClearance(undefined)).toBe(16);
    expect(footerClearance(Number.NaN)).toBe(16);
  });
});
