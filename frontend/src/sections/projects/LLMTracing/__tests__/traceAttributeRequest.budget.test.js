import { describe, expect, it } from "vitest";
import axiosInstance from "src/utils/axios";
import {
  ATTRIBUTE_KEY_BUDGET_MESSAGE,
  getRequestedTraceAttributeKeys,
  isAttributeKeyBudgetError,
} from "../traceAttributeRequest";

describe("traceAttributeRequest budget helpers", () => {
  it("detects flattened axios interceptor 400 attribute_keys_over_budget errors", async () => {
    const adapter = async (config) => {
      const error = new Error("Request failed with status code 400");
      error.config = config;
      error.isAxiosError = true;
      error.response = {
        status: 400,
        statusText: "Bad Request",
        headers: {},
        config,
        data: {
          status: false,
          code: "attribute_keys_over_budget",
          message: "Request at most 100 attribute keys (512 chars each).",
        },
      };
      throw error;
    };

    let caught;
    try {
      await axiosInstance.get("/tracer/users/", { adapter });
    } catch (err) {
      caught = err;
    }

    expect(isAttributeKeyBudgetError(caught)).toBe(true);
    expect(ATTRIBUTE_KEY_BUDGET_MESSAGE).toMatch(/custom attribute columns/i);
  });

  it("ignores generic 400 invalid errors and deduplicates visible custom columns", () => {
    expect(
      isAttributeKeyBudgetError({ statusCode: 400, code: "invalid" }),
    ).toBe(false);
    expect(
      getRequestedTraceAttributeKeys([
        { id: "a", groupBy: "Custom Columns", isVisible: true },
        { id: "a", groupBy: "Custom Columns", isVisible: true },
        { id: "b", groupBy: "Custom Columns", isVisible: false },
        { id: "skills", groupBy: "Custom Columns", isVisible: true },
      ]),
    ).toEqual(["a"]);
  });
});
