import { describe, expect, it } from "vitest";
import {
  EMPTY_FILTERS,
  activeFilterCount,
  hasFilters,
  toolCallParams,
} from "./toolCalls";

describe("MCP toolCalls attribution filters (connector_id, user_id, api_key_id)", () => {
  it("passes connector_id, user_id, and api_key_id to toolCallParams", () => {
    const filters = {
      ...EMPTY_FILTERS,
      connectorId: "slack",
      userId: "usr_42",
      apiKeyId: "key_live_9",
    };
    expect(hasFilters(filters)).toBe(true);
    expect(activeFilterCount(filters)).toBe(3);
    expect(toolCallParams(filters)).toMatchObject({
      connector_id: "slack",
      user_id: "usr_42",
      api_key_id: "key_live_9",
    });
  });

  it("counts the scope Analytics opens the list with as a filter", () => {
    const filters = { ...EMPTY_FILTERS, scope: "personal" };
    expect(toolCallParams(filters).scope).toBe("personal");
    expect(hasFilters(filters)).toBe(true);
    expect(activeFilterCount(filters)).toBe(1);
  });

  it("omits empty attribution filters", () => {
    const params = toolCallParams(EMPTY_FILTERS);
    expect(params.connector_id).toBeUndefined();
    expect(params.user_id).toBeUndefined();
    expect(params.api_key_id).toBeUndefined();
    expect(hasFilters(EMPTY_FILTERS)).toBe(false);
    expect(activeFilterCount(EMPTY_FILTERS)).toBe(0);
  });
});
