import { describe, expect, it } from "vitest";
import { transformDefaultData } from "../common";

const saved = (run_prompt_config) =>
  transformDefaultData(
    {
      name: "Answer",
      model: "gpt-4o",
      messages: [{ role: "user", content: [{ type: "text", text: "Hi" }] }],
      run_prompt_config,
    },
    [],
  ).config;

describe("edit form template format", () => {
  it("does not choose a format for a column saved without one", () => {
    expect(saved({ providers: "openai" })).not.toHaveProperty(
      "template_format",
    );
  });

  it.each(["mustache", "jinja"])("keeps the saved %s format", (format) => {
    expect(saved({ template_format: format }).template_format).toBe(format);
  });
});
