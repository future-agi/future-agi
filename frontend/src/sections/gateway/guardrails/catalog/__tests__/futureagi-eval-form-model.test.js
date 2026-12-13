import { describe, expect, it } from "vitest";
import { CATALOG } from "../index";
import { formToConfig, formValuesFor } from "../form-model";

const evalMeta = CATALOG.find((c) => c.name === "futureagi-eval");

describe("futureagi-eval Rules form model", () => {
  it("starts a new form with an empty base_url and omits base_url from saved payload by default", () => {
    expect(evalMeta).toBeTruthy();

    const initial = formValuesFor(evalMeta, null, () => "block");
    expect(initial.fields.base_url).toBe("");

    const saved = formToConfig(evalMeta, initial.fields, {});
    expect(saved).not.toHaveProperty("base_url");
  });

  it("includes base_url in the saved payload when the user explicitly enters one", () => {
    const initial = formValuesFor(evalMeta, null, () => "block");
    const saved = formToConfig(
      evalMeta,
      { ...initial.fields, base_url: "https://eval.internal.example.com" },
      {},
    );
    expect(saved.base_url).toBe("https://eval.internal.example.com");
  });
});
