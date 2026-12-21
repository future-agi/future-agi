import { describe, it, expect } from "vitest";
import {
  conditionalNodeFormSchema,
  getNodeFormSchema,
  isSingleVariableReference,
} from "../forms/nodeFormSchemas";
import { getDefaultValues, mapNodeDetailToNodeData } from "../nodeFormUtils";
import { buildConditionalConfig } from "../forms/ConditionalNodeForm";
import { NODE_TYPES } from "../../../utils/constants";

const validForm = {
  name: "route_ticket",
  branches: [
    {
      id: "if",
      label: "High priority",
      logical_operator: "and",
      conditions: [
        {
          left: "{{classifier.priority}}",
          operator: "==",
          right: "high",
        },
      ],
    },
  ],
};

describe("isSingleVariableReference", () => {
  it("accepts empty string and single {{variable}} references", () => {
    expect(isSingleVariableReference("")).toBe(true);
    expect(isSingleVariableReference("{{node_1.response}}")).toBe(true);
    expect(isSingleVariableReference("  {{ node_1.response.score }}  ")).toBe(
      true,
    );
  });

  it("rejects literal strings, empty braces, and multiple references", () => {
    expect(isSingleVariableReference("plain_text")).toBe(false);
    expect(isSingleVariableReference("{{}}")).toBe(false);
    expect(isSingleVariableReference("{{a}} {{b}}")).toBe(false);
    expect(isSingleVariableReference("prefix {{a}}")).toBe(false);
  });
});

describe("conditionalNodeFormSchema", () => {
  it("accepts a valid single-branch conditional form", () => {
    const result = conditionalNodeFormSchema.safeParse(validForm);
    expect(result.success).toBe(true);
  });

  it("accepts multiple branches with different operators including unary", () => {
    const result = conditionalNodeFormSchema.safeParse({
      name: "route_ticket",
      branches: [
        {
          id: "if",
          label: "If",
          logical_operator: "and",
          conditions: [
            { left: "{{a.score}}", operator: ">=", right: "0.8" },
            { left: "{{a.tags}}", operator: "contains", right: "vip" },
          ],
        },
        {
          id: "else_if_1",
          label: "Fallback check",
          logical_operator: "or",
          conditions: [{ left: "{{a.note}}", operator: "is_not_empty" }],
        },
      ],
    });
    expect(result.success).toBe(true);
  });

  it("rejects empty branches list", () => {
    const result = conditionalNodeFormSchema.safeParse({
      name: "route_ticket",
      branches: [],
    });
    expect(result.success).toBe(false);
  });

  it("rejects reserved 'else' branch id", () => {
    const result = conditionalNodeFormSchema.safeParse({
      name: "route_ticket",
      branches: [
        {
          id: "else",
          label: "Else",
          logical_operator: "and",
          conditions: [],
        },
      ],
    });
    expect(result.success).toBe(false);
  });

  it("rejects duplicate branch ids", () => {
    const result = conditionalNodeFormSchema.safeParse({
      name: "route_ticket",
      branches: [
        { id: "if", label: "First", logical_operator: "and", conditions: [] },
        { id: "if", label: "Second", logical_operator: "or", conditions: [] },
      ],
    });
    expect(result.success).toBe(false);
  });

  it("rejects non-reference left operands", () => {
    const result = conditionalNodeFormSchema.safeParse({
      name: "route_ticket",
      branches: [
        {
          id: "if",
          label: "If",
          logical_operator: "and",
          conditions: [{ left: "not_a_ref", operator: "==", right: "x" }],
        },
      ],
    });
    expect(result.success).toBe(false);
  });

  it("rejects unsupported operators", () => {
    const result = conditionalNodeFormSchema.safeParse({
      name: "route_ticket",
      branches: [
        {
          id: "if",
          label: "If",
          logical_operator: "and",
          conditions: [{ left: "{{a.x}}", operator: "starts_with", right: "y" }],
        },
      ],
    });
    expect(result.success).toBe(false);
  });
});

describe("getNodeFormSchema dispatch", () => {
  it("returns conditionalNodeFormSchema for CONDITIONAL nodes", () => {
    expect(getNodeFormSchema(NODE_TYPES.CONDITIONAL)).toBe(
      conditionalNodeFormSchema,
    );
  });
});

describe("getDefaultValues — conditional", () => {
  it("returns default If branch for a fresh conditional node", () => {
    const values = getDefaultValues({
      type: NODE_TYPES.CONDITIONAL,
      data: { label: "conditional_node_1" },
    });
    expect(values.name).toBe("conditional_node_1");
    expect(values.branches).toEqual([
      {
        id: "if",
        label: "If",
        logical_operator: "and",
        conditions: [],
      },
    ]);
  });

  it("hydrates branches and conditions from stored config", () => {
    const values = getDefaultValues({
      type: NODE_TYPES.CONDITIONAL,
      data: {
        label: "route_ticket",
        config: {
          branches: [
            {
              id: "if",
              label: "VIP",
              logical_operator: "or",
              conditions: [
                { left: "{{a.tier}}", operator: "==", right: "vip" },
              ],
            },
          ],
        },
      },
    });
    expect(values.branches).toEqual([
      {
        id: "if",
        label: "VIP",
        logical_operator: "or",
        conditions: [{ left: "{{a.tier}}", operator: "==", right: "vip" }],
      },
    ]);
  });
});

describe("mapNodeDetailToNodeData — conditional", () => {
  it("preserves config and ports from API node detail", () => {
    const config = {
      branches: [
        {
          id: "if",
          label: "If",
          logical_operator: "and",
          conditions: [{ left: "{{a.ok}}", operator: "==", right: "true" }],
        },
      ],
    };
    const ports = [
      { id: "p1", display_name: "if", direction: "output" },
      { id: "p2", display_name: "else", direction: "output" },
    ];
    const mapped = mapNodeDetailToNodeData(
      { name: "branch_1", config, ports },
      {
        id: "n-1",
        type: NODE_TYPES.CONDITIONAL,
        data: { label: "old_name", config: {} },
      },
    );
    expect(mapped.data.label).toBe("branch_1");
    expect(mapped.data.config).toEqual(config);
    expect(mapped.data.ports).toEqual(ports);
  });
});

describe("buildConditionalConfig", () => {
  it("omits right operand for unary operators and trims left", () => {
    const config = buildConditionalConfig({
      branches: [
        {
          id: "if",
          label: "  Check empty  ",
          logical_operator: "and",
          conditions: [
            {
              left: " {{a.msg}} ",
              operator: "is_empty",
              right: "ignored",
            },
            {
              left: "{{a.code}}",
              operator: "==",
              right: "200",
            },
          ],
        },
      ],
    });

    expect(config).toEqual({
      branches: [
        {
          id: "if",
          label: "Check empty",
          logical_operator: "and",
          conditions: [
            { left: "{{a.msg}}", operator: "is_empty" },
            { left: "{{a.code}}", operator: "==", right: "200" },
          ],
        },
      ],
    });
  });
});
