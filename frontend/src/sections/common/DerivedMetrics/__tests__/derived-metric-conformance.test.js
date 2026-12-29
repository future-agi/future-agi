import { describe, expect, it } from "vitest";
import {
  compileFormula,
  definitionErrors,
  evaluateFormula,
} from "../formulaModel";
import conformance from "./derived-metric-conformance.json";

// The backend preview and PUT/readback tests consume this exact same fixture.
describe("shared derived metric expression contract", () => {
  it.each(conformance.cases)("accepts $formula", ({ formula, value, parts }) => {
    expect(
      definitionErrors(
        { name: "overall", formula, format: "number" },
        conformance.metric_defs,
      ),
    ).toEqual({});
    const compiled = compileFormula(formula, conformance.metric_defs);
    expect(compiled.error).toBeUndefined();
    expect(evaluateFormula(compiled, conformance.aggregate)).toEqual({
      value,
      parts,
    });
  });

  it.each(conformance.invalid)("refuses %s", (formula) => {
    expect(compileFormula(formula, conformance.metric_defs).error).toBeTruthy();
  });
});
