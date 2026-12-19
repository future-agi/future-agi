import { describe, expect, it } from "vitest";

import {
  cleanFilters,
  describeFilters,
  hasFilters,
  keyChoices,
  keyLabeler,
  keyValueFor,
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

  it("offers keys by gateway key id and reads stored ids as names", () => {
    const choices = keyChoices([
      { name: "billing-prod", gatewayKeyId: "gk-b2" },
      { name: "checkout-prod", gateway_key_id: "gk-c" },
      { name: "billing-prod", gatewayKeyId: "gk-b1" },
      { name: "no-id" },
      { name: "dup", gatewayKeyId: "gk-c" },
    ]);
    expect(choices).toEqual([
      { id: "gk-b1", name: "billing-prod" },
      { id: "gk-b2", name: "billing-prod" },
      { id: "gk-c", name: "checkout-prod" },
    ]);
    const label = keyLabeler(choices);
    expect(label("gk-c")).toBe("checkout-prod");
    // A name saved before ids, or an id the org no longer has, as stored.
    expect(label("checkout-prod")).toBe("checkout-prod");
    expect(label("gk-gone")).toBe("gk-gone");
    expect(describeFilters({ api_keys: ["gk-c", "legacy-name"] }, label)).toBe(
      "Keys checkout-prod, legacy-name",
    );
  });

  it("stores typed text naming one key as its id", () => {
    const choices = [
      { id: "gk-b1", name: "billing-prod" },
      { id: "gk-b2", name: "billing-prod" },
      { id: "gk-c", name: "checkout-prod" },
    ];
    expect(keyValueFor(choices, " checkout-prod ")).toBe("gk-c");
    expect(keyValueFor(choices, "gk-b2")).toBe("gk-b2");
    // Two keys share the name: kept as typed rather than guessed.
    expect(keyValueFor(choices, "billing-prod")).toBe("billing-prod");
    expect(keyValueFor(choices, "gk-other")).toBe("gk-other");
    expect(keyValueFor(choices, "  ")).toBe("");
  });
});
