import { describe, expect, it } from "vitest";
import { skeleton } from "../skeleton";

const fill = (mode) =>
  skeleton({ palette: { mode }, shape: { borderRadius: 4 } }).MuiSkeleton
    .styleOverrides.root.backgroundColor;

describe("skeleton bars", () => {
  it("step up from the page surface in dark, one step above the card fill", () => {
    expect(fill("dark")).toBe("#3F3F46");
  });
  it("keep their light fill", () => {
    expect(fill("light")).toBe("#E4E4E7");
  });
});
