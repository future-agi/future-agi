import { describe, it, expect } from "vitest";
import { LIST_ITEMS } from "../common";

// The three numbered steps on the empty Scenarios page.
describe("Scenarios empty page steps", () => {
  it("reads as plain, correct English", () => {
    expect(
      LIST_ITEMS.map(({ title, description }) => ({ title, description })),
    ).toEqual([
      {
        title: "Define scenario details",
        description:
          "Name the scenario, pick the agent to test and say how many scenarios to\u00a0generate.",
      },
      {
        title: "Build the conversation",
        description:
          "Draw the flow in the workflow builder, import a dataset, or upload scripts for your agent to\u00a0follow.",
      },
      {
        title: "Add personas and inputs",
        description:
          "Choose who is calling and add the details that make each scenario\u00a0different.",
      },
    ]);
  });

  it("uses sentence case titles and keeps the last word of a step with its neighbour", () => {
    LIST_ITEMS.forEach(({ title, description }) => {
      expect(title).toBe(title.charAt(0) + title.slice(1).toLowerCase());
      expect(description).toMatch(/\S\u00a0\S+\.$/);
    });
  });

  it("uses no product jargon in the steps", () => {
    LIST_ITEMS.forEach(({ description }) =>
      expect(description).not.toMatch(/persona behavior|custom columns/i),
    );
  });

  it("has no 'ot' typo for 'or'", () => {
    LIST_ITEMS.forEach(({ description }) =>
      expect(description).not.toMatch(/\bot\b/),
    );
  });
});
