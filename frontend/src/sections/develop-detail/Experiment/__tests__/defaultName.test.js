import { describe, expect, it } from "vitest";
import { defaultExperimentName } from "../defaultName";
import { defaultPromptName } from "../firstPromptModel";

const NOW = new Date(2026, 10, 24).getTime();

describe("default experiment name", () => {
  it("keeps a short dataset name whole", () => {
    expect(defaultExperimentName("support-faq", NOW)).toBe(
      "support-faq · 24 Nov",
    );
  });

  it("keeps a long dataset name whole, with no ellipsis in the value", () => {
    const name = defaultExperimentName("support-qa-w1r4nokey1440light", NOW);
    expect(name).toBe("support-qa-w1r4nokey1440light · 24 Nov");
    expect(name).not.toMatch(/…|\.\.\./);
  });

  it("keeps a many-word dataset name whole", () => {
    const now = Date.UTC(2026, 10, 2, 12);
    expect(
      defaultExperimentName(
        "Customer support escalation transcripts for Q4 review",
        now,
      ),
    ).toBe("Customer support escalation transcripts for Q4 review · 2 Nov");
  });

  it("cuts only a dataset name past the name limit, plainly, so it can be saved", () => {
    const name = defaultExperimentName("A".repeat(300), NOW);
    expect(Array.from(name)).toHaveLength(255);
    expect(name).toBe(`${"A".repeat(255 - " · 24 Nov".length)} · 24 Nov`);
    expect(name).not.toMatch(/…|\.\.\./);
  });

  it("names the experiment when there is no dataset name", () => {
    expect(defaultExperimentName("  ", NOW)).toBe("New experiment · 24 Nov");
  });

  it("the prompt name keeps the whole dataset name", () => {
    expect(defaultPromptName("support-qa-w1r4nokey1440light")).toBe(
      "support-qa-w1r4nokey1440light prompt",
    );
    expect(defaultPromptName("Customer support escalation transcripts")).toBe(
      "Customer support escalation transcripts prompt",
    );
  });
});
