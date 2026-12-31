import { describe, expect, it } from "vitest";
import { replaceVariablesWithFields } from "../common";

const replace = (text, allColumns) =>
  replaceVariablesWithFields(
    text,
    [...text.matchAll(/{{\s*([^{}]+?)\s*}}/g)],
    allColumns,
  );

const specialNames = [
  "C++",
  "Price (USD",
  "1) Question",
  "Cost (USD)",
  "Price(USD)",
];

describe("replaceVariablesWithFields", () => {
  it.each(specialNames)("maps a column named %s to its field", (headerName) => {
    expect(
      replace(`Compare {{${headerName}}} with {{ ${headerName} }}`, [
        { headerName, field: "col-1" },
      ]),
    ).toEqual({
      text: "Compare {{col-1}} with {{col-1}}",
      invalidVariables: [],
    });
  });

  it("keeps dollar signs literal in names and fields", () => {
    for (const value of ["$&", "$1", "$$"]) {
      expect(
        replace(`Rate {{${value}}}`, [{ headerName: value, field: "col-1" }]),
      ).toEqual({ text: "Rate {{col-1}}", invalidVariables: [] });
      expect(
        replace("Rate {{Score}}", [{ headerName: "Score", field: value }]),
      ).toEqual({ text: `Rate {{${value}}}`, invalidVariables: [] });
    }
  });

  it("keeps dollar signs literal in JSON paths and indexed columns", () => {
    expect(
      replace("Read {{Meta (raw).$&}}", [
        { headerName: "Meta (raw)", field: "col-1", dataType: "json" },
      ]),
    ).toEqual({ text: "Read {{col-1.$&}}", invalidVariables: [] });
    expect(
      replace("Show {{Photo[0]}}", [
        { headerName: "Photo", field: "$&", dataType: "images" },
      ]),
    ).toEqual({ text: "Show {{$&[0]}}", invalidVariables: [] });
  });
});
