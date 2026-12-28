import { describe, expect, it } from "vitest";
import { errorTypeLabel } from "../errorTypeLabel";

describe("errorTypeLabel", () => {
  it("splits a type's words and leaves an eval's name as it is", () => {
    expect(errorTypeLabel("ToolSelectionError")).toBe("Tool Selection");
    expect(errorTypeLabel("Write a DB migration: handled right")).toBe(
      "Write a DB migration: handled right",
    );
    expect(errorTypeLabel("KB Groundedness")).toBe("KB Groundedness");
    expect(errorTypeLabel(null)).toBe("");
  });
});
