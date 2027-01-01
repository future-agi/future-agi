import { describe, expect, it } from "vitest";
import {
  categoryDisplayName,
  toCategoryOptions,
} from "../promptTemplateCategories";

describe("categoryDisplayName", () => {
  it.each([
    ["support", "Support"],
    ["analytics", "Analytics"],
    ["sales & outreach", "Sales & outreach"],
    ["RAG & QA", "RAG & QA"],
    ["SQL & Data", "SQL & Data"],
    ["iOS", "iOS"],
  ])("shows %s as %s", (name, shown) => {
    expect(categoryDisplayName(name)).toBe(shown);
  });
});

describe("toCategoryOptions", () => {
  it("gives one option per category, whatever the case and the order", () => {
    const support = [{ name: "Support", displayName: "Support" }];
    expect(toCategoryOptions(["support", "Support"])).toEqual(support);
    expect(toCategoryOptions(["Support", "support"])).toEqual(support);
  });

  it("leaves out empty categories and keeps the order", () => {
    expect(toCategoryOptions([null, "RAG & QA", "", "  ", "legacy"])).toEqual([
      { name: "RAG & QA", displayName: "RAG & QA" },
      { name: "legacy", displayName: "Legacy" },
    ]);
    expect(toCategoryOptions(undefined)).toEqual([]);
  });
});
