import { describe, expect, it } from "vitest";
import { generateValidationSchema } from "./validation";
import {
  displayEvalDescription,
  readInstanceDescription,
} from "./instanceDescription";

const baseForm = {
  name: "toxicity-check",
  saveAsTemplate: false,
  config: {
    mapping: {},
    config: {},
    reasonColumn: true,
  },
};

describe("evaluation instance description", () => {
  const schema = generateValidationSchema({ config: {}, requiredKeys: [] });

  it("accepts a filled description and an empty one", () => {
    const filled = schema.parse({
      ...baseForm,
      description: "Checks replies on this dataset",
    });
    const empty = schema.parse({ ...baseForm, description: "" });
    const omitted = schema.parse(baseForm);

    expect(filled.config.description).toBe("Checks replies on this dataset");
    expect(empty.config.description).toBe("");
    expect(omitted.config.description).toBe("");
    expect(filled.description).toBeUndefined();
  });

  it("reads the saved instance note instead of the template description", () => {
    expect(
      readInstanceDescription({
        description: "Template blurb",
        instance_description: "Saved note",
      }),
    ).toBe("Saved note");
    expect(
      readInstanceDescription({
        description: "Template blurb",
        config: { description: "Saved in config" },
      }),
    ).toBe("Saved in config");
    expect(readInstanceDescription({ description: "Template blurb" })).toBe("");
  });

  it("shows the instance note when one is saved, otherwise the template text", () => {
    expect(
      displayEvalDescription({
        description: "Template blurb",
        instance_description: "Saved note",
      }),
    ).toBe("Saved note");
    expect(displayEvalDescription({ description: "Template blurb" })).toBe(
      "Template blurb",
    );
  });
});
