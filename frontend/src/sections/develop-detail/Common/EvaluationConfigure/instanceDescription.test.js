import { describe, expect, it } from "vitest";
import {
  configDescriptionField,
  displayEvalDescription,
  readInstanceDescription,
} from "./instanceDescription";

// Form validation and the config.description payload nesting are covered by
// EvaluationConfigureForm.description.test.jsx.
describe("evaluation instance description", () => {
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
    expect(
      readInstanceDescription({
        description: "Template blurb",
        storedBinding: { config: { description: "Saved on the binding" } },
      }),
    ).toBe("Saved on the binding");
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

  it("writes config.description only for an applicable string, including empty", () => {
    expect(configDescriptionField("Saved note", true)).toEqual({
      description: "Saved note",
    });
    expect(configDescriptionField("", true)).toEqual({ description: "" });
    expect(configDescriptionField("", false)).toEqual({});
    expect(configDescriptionField(undefined, true)).toEqual({});
    expect(configDescriptionField("Saved note", false)).toEqual({});
  });
});
