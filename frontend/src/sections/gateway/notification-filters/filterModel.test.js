import { describe, expect, it } from "vitest";

import {
  cleanFilters,
  describeFilters,
  hasFilters,
  otherMetadataRows,
} from "./filterModel";

describe("notification filters", () => {
  it("cleans a filter to the shape the server keeps", () => {
    expect(cleanFilters(undefined)).toEqual({});
    expect(
      cleanFilters({
        api_keys: [" checkout-prod ", "checkout-prod", ""],
        metadata: { application: ["checkout"], service: [], "": ["x"] },
        status_classes: ["5xx", "3xx"],
      }),
    ).toEqual({
      api_keys: ["checkout-prod"],
      metadata: { application: ["checkout"] },
      status_classes: ["5xx"],
    });
  });

  it("says whether a filter narrows anything, and what", () => {
    expect(hasFilters({ api_keys: [], metadata: {} })).toBe(false);
    expect(describeFilters({})).toBe("");
    expect(
      describeFilters({
        api_keys: ["checkout-prod"],
        metadata: { application: ["checkout"], featureId: ["f-1", "f-2"] },
        status_classes: ["5xx", "provider"],
      }),
    ).toBe(
      "Keys checkout-prod · application checkout · featureId f-1, f-2 · Status 5xx, Provider",
    );
  });

  it("lists metadata other than application and service as free rows", () => {
    expect(
      otherMetadataRows({
        metadata: { application: ["a"], featureId: ["f-1"] },
      }),
    ).toEqual([{ key: "featureId", values: ["f-1"] }]);
  });
});
