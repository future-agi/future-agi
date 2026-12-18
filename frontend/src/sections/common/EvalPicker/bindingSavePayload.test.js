import { describe, expect, it } from "vitest";
import { buildBindingSavePayload } from "./bindingSavePayload";

const selection = {
  name: "quality-eval",
  templateId: "template-1",
  mapping: { output: "col-1" },
  config: { model: "turing_large" },
};

describe("buildBindingSavePayload instance description", () => {
  it("persists a dataset note, including an empty one that clears it", () => {
    expect(
      buildBindingSavePayload({ ...selection, description: "Saved note" }).config
        .description,
    ).toBe("Saved note");
    expect(
      buildBindingSavePayload({ ...selection, description: "" }).config
        .description,
    ).toBe("");
  });

  it("omits description when the selection does not carry one", () => {
    const payload = buildBindingSavePayload(selection);
    expect(payload.config).not.toHaveProperty("description");
    expect(payload).not.toHaveProperty("description");
  });
});
