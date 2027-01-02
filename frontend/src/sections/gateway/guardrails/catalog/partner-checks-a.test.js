import { describe, expect, it } from "vitest";

import { formIsComplete, formValuesFor } from "./form-model";
import { PARTNER_CHECKS_A } from "./partner-checks-a";

describe("OME-1802: Future AGI Eval guardrail catalog defaults", () => {
  it("does not pre-fill https://api.futureagi.com as defaultValue for base_url", () => {
    const check = PARTNER_CHECKS_A.find((c) => c.name === "futureagi-eval");
    expect(check).toBeDefined();

    const baseUrlField = check.fields.find((f) => f.key === "base_url");
    expect(baseUrlField).toBeDefined();
    expect(baseUrlField.defaultValue).toBeUndefined();
    expect(baseUrlField.placeholder).not.toBe("https://api.futureagi.com");
    expect(baseUrlField.helperText).toMatch(/Leave empty to use this platform/i);
  });
});

describe("Presidio PII guardrail endpoint", () => {
  const presidio = PARTNER_CHECKS_A.find((c) => c.name === "presidio-pii");
  const endpointField = presidio.fields.find((f) => f.key === "endpoint");
  const actionOf = (check) => check.action;

  it("is required and suggests no address on the gateway's own machine", () => {
    expect(endpointField.required).toBe(true);
    expect(endpointField.defaultValue).toBeUndefined();
    expect(endpointField.placeholder).toMatch(/^https:\/\//);
    expect(endpointField.placeholder).not.toMatch(/localhost|127\.|\[?::1/);
    expect(endpointField.helperText).toMatch(/gateway must be able to reach/i);
  });

  it("keeps a new check incomplete until an endpoint is entered", () => {
    const form = formValuesFor(presidio, null, actionOf);
    const withEndpoint = (endpoint) => ({
      ...form,
      fields: { ...form.fields, endpoint },
    });

    expect(form.fields.endpoint).toBe("");
    expect(formIsComplete(presidio, form)).toBe(false);
    expect(formIsComplete(presidio, withEndpoint("   "))).toBe(false);
    expect(
      formIsComplete(presidio, withEndpoint("https://presidio.example.com")),
    ).toBe(true);
  });

  it.each(["https://presidio.example.com", "http://localhost:5001"])(
    "keeps a check stored with %s complete and shows its address",
    (endpoint) => {
      const check = {
        enabled: true,
        action: "block",
        config: { provider: "presidio", endpoint },
      };
      const form = formValuesFor(presidio, check, actionOf);

      expect(form.fields.endpoint).toBe(endpoint);
      expect(formIsComplete(presidio, form)).toBe(true);
    },
  );
});
