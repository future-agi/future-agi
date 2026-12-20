import { describe, expect, it } from "vitest";
import { compileGridExpression, gridRowScope } from "../gridScope";
import { evaluateExpression } from "../expression";
import { gridColumnsFromConfig } from "../gridDoorModel";

const ctx = {
  columns: [
    { id: "object", name: "Data object", data_type: "json" },
    { id: "items", name: "items", data_type: "array" },
  ],
};

describe("grid expression paths", () => {
  it("validates and reads nested JSON and list values without prototype access", () => {
    const compiled = compileGridExpression("len(`Data object`.items.0)", ctx);
    expect(compiled.error).toBeUndefined();
    const scope = gridRowScope(
      { values: { object: '{"items":["hello"]}' } },
      ctx,
    );
    expect(evaluateExpression(compiled.ast, scope)).toBe(5);
    const inherited = compileGridExpression("`Data object`.constructor", ctx);
    expect(inherited.error).toBeUndefined();
    expect(evaluateExpression(inherited.ast, scope)).toBeNull();
    const list = compileGridExpression("items.0", ctx);
    expect(list.error).toBeUndefined();
    expect(
      evaluateExpression(list.ast, gridRowScope({ values: { items: [7] } }, ctx)),
    ).toBe(7);
  });

  it.each(["evaluation", "experiment_evaluation", "optimisation_evaluation"])(
    "builds verdict fields from the stored %s source in a live table response",
    (origin_type) => {
      const response = {
        status: true,
        result: {
          column_config: [
            {
              id: "quality",
              name: "Quality",
              data_type: "boolean",
              source_type: "text",
              origin_type,
              role: null,
              is_visible: true,
              is_frozen: null,
              metadata: { run_prompt: false, run_prompt_id: [] },
            },
          ],
          table: [
            { row_id: "first", quality: { cell_value: "Failed", status: "pass" } },
            { row_id: "second", quality: { cell_value: "Passed", status: "pass" } },
          ],
        },
      };
      const columns = gridColumnsFromConfig(response.result.column_config);
      expect(columns).toEqual([
        {
          id: "quality",
          name: "Quality",
          data_type: "boolean",
          role: "eval",
          deleted: false,
        },
      ]);
      const context = { columns };
      for (const [expr, expected] of [
        ["Quality = fail", [true, false]],
        ["Quality = pass", [false, true]],
        ['Quality.verdict = "pass"', [false, true]],
        ["Quality.verdict", ["fail", "pass"]],
      ]) {
        const compiled = compileGridExpression(expr, context);
        expect(compiled.error).toBeUndefined();
        expect(
          response.result.table.map((row) =>
            evaluateExpression(
              compiled.ast,
              gridRowScope(
                { id: row.row_id, values: { quality: row.quality.cell_value } },
                context,
              ),
            ),
          ),
        ).toEqual(expected);
      }
    },
  );
});
