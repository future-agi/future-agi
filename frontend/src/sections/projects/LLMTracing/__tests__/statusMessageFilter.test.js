import { describe, expect, it } from "vitest";
import { buildApiFilterFromPanelRow } from "src/api/contracts/filter-contract";
import {
  getTraceFilterFields,
  toStaticFilterProperty,
} from "../TraceFilterPanel";

// Row 62: filter Observe traces and spans by span status message, and by the
// error.type attribute as an "Error Type" facet.

const fieldFor = (tab, value) =>
  getTraceFilterFields(tab).find((field) => field.value === value);

describe("status message and error type filter fields", () => {
  it.each(["trace", "spans"])("offers Status Message on the %s tab", (tab) => {
    expect(fieldFor(tab, "status_message")).toMatchObject({
      value: "status_message",
      label: "Status Message",
      type: "string",
    });
  });

  it.each(["trace", "spans"])("offers Error Type on the %s tab", (tab) => {
    expect(fieldFor(tab, "error_type")).toMatchObject({
      value: "error_type",
      label: "Error Type",
      type: "string",
    });
  });

  it("is a system field that accepts typed (free-text) values", () => {
    const property = toStaticFilterProperty(
      fieldFor("spans", "status_message"),
      true,
    );
    expect(property).toMatchObject({
      id: "status_message",
      name: "Status Message",
      category: "system",
      apiColType: "SYSTEM_METRIC",
      type: "string",
      allowCustomValue: true,
    });
  });

  it.each([
    ["contains", "rate limit", "contains", "rate limit"],
    ["not_contains", "timeout", "not_contains", "timeout"],
    ["in", ["Rate limit exceeded"], "in", ["Rate limit exceeded"]],
  ])(
    "sends a %s row as a SYSTEM_METRIC status_message filter",
    (operator, value, filterOp, filterValue) => {
      expect(
        buildApiFilterFromPanelRow({
          field: "status_message",
          fieldName: "Status Message",
          fieldType: "string",
          apiColType: "SYSTEM_METRIC",
          operator,
          value,
        }),
      ).toEqual({
        column_id: "status_message",
        display_name: "Status Message",
        filter_config: {
          col_type: "SYSTEM_METRIC",
          filter_type: "text",
          filter_op: filterOp,
          filter_value: filterValue,
        },
      });
    },
  );
});
