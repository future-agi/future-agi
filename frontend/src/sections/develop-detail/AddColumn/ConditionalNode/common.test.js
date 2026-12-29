import { describe, it, expect } from "vitest";
import {
  getConditionalNodeDefaultValues,
  getConditionalNodeValidation,
} from "./common";

const allColumns = [
  { headerName: "input", field: "col_input" },
  { headerName: "payload", field: "col_payload" },
];

// Saved metadata is snake_case (the shape transformFormToApi writes): branch_type,
// branch_node_config. The transform must read those keys and rebuild camelCase form values.
describe("getConditionalNodeDefaultValues", () => {
  it("round-trips a saved run_prompt config into edit-form defaults", () => {
    const saved = {
      new_column_name: "verdict",
      config: [
        {
          branch_type: "if",
          condition: "{{col_input}} == 'yes'",
          branch_node_config: { type: "run_prompt", config: { prompt: "hi" } },
        },
      ],
    };

    const result = getConditionalNodeDefaultValues(saved, allColumns);

    expect(result.newColumnName).toBe("verdict");
    expect(result.config[0].branchType).toBe("if");
    expect(result.config[0].condition).toBe("{{input}} == 'yes'");
    expect(result.config[0].branchNodeConfig).toEqual({
      type: "run_prompt",
      config: { prompt: "hi" },
    });
  });

  it("loads a partial post-failure config without throwing", () => {
    const partial = {
      config: [
        { branch_type: "if", condition: null, branch_node_config: undefined },
        {
          branch_type: "else",
          condition: null,
          branch_node_config: { type: "run_prompt" },
        },
      ],
    };

    const result = getConditionalNodeDefaultValues(partial, allColumns);

    expect(result.config[0].condition).toBe("");
    expect(result.config[0].branchNodeConfig).toEqual({
      type: "",
      config: null,
    });
    expect(result.config[1].branchType).toBe("else");
    expect(result.config[1].branchNodeConfig).toEqual({
      type: "run_prompt",
      config: null,
    });
  });

  it("round-trips dot-notation and array-indexed criteria between names and column IDs", () => {
    const schema = getConditionalNodeValidation(allColumns, false);
    const parsed = schema.parse({
      newColumnName: "tier_check",
      config: [
        {
          branchType: "if",
          condition:
            "{{payload.user.tier}} == 'pro' and {{ payload.items[0].name }} == 'alpha'",
          branchNodeConfig: {
            type: "static_value",
            config: { value: "match" },
          },
        },
      ],
    });

    expect(parsed.config[0].condition).toBe(
      "{{col_payload.user.tier}} == 'pro' and {{col_payload.items[0].name}} == 'alpha'",
    );

    const restored = getConditionalNodeDefaultValues(
      {
        new_column_name: "tier_check",
        config: [
          {
            branch_type: "if",
            condition: parsed.config[0].condition,
            branch_node_config: parsed.config[0].branchNodeConfig,
          },
        ],
      },
      allColumns,
    );

    expect(restored.config[0].condition).toBe(
      "{{payload.user.tier}} == 'pro' and {{payload.items[0].name}} == 'alpha'",
    );
  });
});
