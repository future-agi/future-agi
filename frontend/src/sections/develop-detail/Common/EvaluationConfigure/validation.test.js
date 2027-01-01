import { describe, expect, it } from "vitest";
import { generateValidationSchema } from "./validation";

const parseConfig = (fields, values, allColumns, requiredColumnIds = []) => {
  const schema = generateValidationSchema(
    { config: fields },
    requiredColumnIds,
    allColumns,
  );
  return schema.parse({
    name: "quality-eval",
    saveAsTemplate: false,
    config: { mapping: {}, config: values, reasonColumn: true },
  }).config.config;
};

const parseField = (type, text, allColumns) =>
  parseConfig({ body: { type } }, { body: text }, allColumns).body;

const specialNames = ["C++", "Price (USD", "1) Question", "Cost (USD)", "2024"];

describe.each(["prompt", "code"])("%s field column references", (type) => {
  it.each(specialNames)("maps a column named %s to its field", (headerName) => {
    expect(
      parseField(type, `Rate {{${headerName}}} and {{${headerName}}}`, [
        { headerName, field: "col-1" },
      ]),
    ).toBe("Rate {{col-1}} and {{col-1}}");
  });

  it("accepts a special column name the text does not use", () => {
    expect(
      parseField(type, "Rate {{Topic}}", [
        { headerName: "C++", field: "col-1" },
        { headerName: "Topic", field: "col-2" },
      ]),
    ).toBe("Rate {{col-2}}");
  });

  it("keeps dollar signs literal in names and fields", () => {
    for (const value of ["$&", "$1", "$$"]) {
      expect(
        parseField(type, `Rate {{${value}}}`, [
          { headerName: value, field: "col-1" },
        ]),
      ).toBe("Rate {{col-1}}");
      expect(
        parseField(type, "Rate {{Score}}", [
          { headerName: "Score", field: value },
        ]),
      ).toBe(`Rate {{${value}}}`);
    }
  });
});

describe("rule prompt column references", () => {
  it.each(specialNames)("numbers a selected column named %s", (headerName) => {
    expect(
      parseConfig(
        { inputs: { type: "rule_string" }, rule: { type: "rule_prompt" } },
        {
          inputs: [{ id: "input-1", value: "col-1" }],
          rule: `Check {{${headerName}}}`,
        },
        [{ headerName, field: "col-1" }],
      ).rule,
    ).toBe("Check {{variable_1}}");
  });
});

describe("required columns in an eval prompt", () => {
  it.each(specialNames)("finds a required column named %s", (headerName) => {
    const evalPrompt = `Grade {{${headerName}}}`;

    expect(
      parseConfig(
        { evalPrompt: { type: "string" } },
        { evalPrompt },
        [{ headerName, field: "col-1" }],
        ["col-1"],
      ),
    ).toEqual({ evalPrompt });
  });
});
