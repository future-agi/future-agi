import { describe, expect, it } from "vitest";
import {
  extractMutationChips,
  formatMutationChip,
  getMaterializationSummary,
  isHeldOutTestSplit,
  isSafeScenarioMediaUrl,
} from "../scenarioMaterialization";

describe("scenarioMaterialization INV-2 mutation chip safety", () => {
  it("never renders sensitive value or corrected_text on mutation chips", () => {
    expect(
      formatMutationChip({
        op: "handwritten_overwrite",
        value: "$999",
        corrected_text: "SECRET_TEXT",
      }),
    ).toBe("handwritten_overwrite");
  });

  it("renders operator label ONLY when heldOut or held-out split context is passed", () => {
    const entry = {
      op: "diagonal_stamp",
      text: "VOID",
      target_field: "grand_total",
      value: "$999",
      corrected_text: "SECRET",
    };

    expect(formatMutationChip(entry, { heldOut: true })).toBe("diagonal_stamp");
    expect(formatMutationChip(entry, { split: "test" })).toBe("diagonal_stamp");
    expect(formatMutationChip(entry, { split: "blind" })).toBe(
      "diagonal_stamp",
    );
    expect(formatMutationChip(entry, { split: "held_out" })).toBe(
      "diagonal_stamp",
    );

    // Non-held-out train split may still show non-sensitive qualifiers like text.
    expect(formatMutationChip(entry, { split: "train" })).toBe(
      "diagonal_stamp: VOID",
    );
  });

  it("extracts perturbations and strips sensitive fields across held-out summaries", () => {
    const spec = {
      type: "utterance",
      spec: {
        domain: "banking_ivr",
        language: "en",
        mutations: [
          {
            op: "handwritten_overwrite",
            value: "$999",
            corrected_text: "SECRET_OVERWRITE",
            text: "HIDDEN_TEXT",
          },
        ],
        perturbations: [{ op: "street_horn_burst", value: "SECRET_HORN" }],
      },
    };

    const chips = extractMutationChips(spec, { split: "test" });
    expect(chips).toEqual(["handwritten_overwrite", "street_horn_burst"]);

    const summary = getMaterializationSummary(spec, { heldOut: true });
    expect(summary).toEqual({
      type: "utterance",
      typeLabel: "Utterance",
      family: "",
      domain: "banking_ivr",
      languages: ["en"],
      mutations: ["handwritten_overwrite", "street_horn_burst"],
    });
  });

  it("recognizes test, blind, and held_out as held-out splits", () => {
    expect(isHeldOutTestSplit({ split: "test" })).toBe(true);
    expect(isHeldOutTestSplit({ split: "blind" })).toBe(true);
    expect(isHeldOutTestSplit({ split: "held_out" })).toBe(true);
    expect(isHeldOutTestSplit({ split: "train" })).toBe(false);
  });

  it("rejects backslash and whitespace/control-char relative URLs like /\\evil.com and /\\t/evil.com (P2-8 / R3 P2-3)", () => {
    expect(isSafeScenarioMediaUrl("/media/invoice.png", "image")).toBe(true);
    expect(isSafeScenarioMediaUrl("//evil.com/invoice.png", "image")).toBe(
      false,
    );
    expect(isSafeScenarioMediaUrl("/\\evil.com/invoice.png", "image")).toBe(
      false,
    );
    expect(isSafeScenarioMediaUrl("/\t/evil.com/invoice.png", "image")).toBe(
      false,
    );
    expect(isSafeScenarioMediaUrl("/\n/evil.com/invoice.png", "image")).toBe(
      false,
    );
    expect(isSafeScenarioMediaUrl("/\r/evil.com/invoice.png", "image")).toBe(
      false,
    );
    expect(isSafeScenarioMediaUrl("/ /evil.com/invoice.png", "image")).toBe(
      false,
    );
  });
});
