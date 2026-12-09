import { describe, expect, it } from "vitest";

import { validateContractedResponse } from "../openapi-contract";
import legacyCreated from "./fixtures/dataset-snapshot-created.json";
import rowSaveCreated from "./fixtures/dataset-version-row-save-created.json";
import runsPage from "./fixtures/results-runs-page.json";

const DATASET = "2b4110cb-b165-4a42-bc61-9656ca3b510e";

const created = (data) =>
  validateContractedResponse({
    status: 201,
    data,
    config: { url: `/model-hub/datasets/${DATASET}/versions/`, method: "post" },
  });

describe("dataset version create response", () => {
  it("accepts a row save, which carries the version and the row id map", () => {
    const result = created(rowSaveCreated);
    expect(result.error?.details).toBeUndefined();
    expect(result.ok).toBe(true);
  });

  it("still accepts an explicit-items snapshot, which returns the version itself", () => {
    expect(created(legacyCreated).ok).toBe(true);
  });

  it("rejects a body that is neither shape", () => {
    expect(created({ status: true, result: { description: "" } }).ok).toBe(
      false,
    );
  });
});

describe("results runs response", () => {
  const runs = (data) =>
    validateContractedResponse({
      status: 200,
      data,
      config: {
        url: `/model-hub/datasets/${DATASET}/runs/`,
        method: "get",
      },
    });

  it("accepts a page whose scope counts the population and says whether it is complete", () => {
    const result = runs(runsPage);
    expect(result.error?.details).toBeUndefined();
    expect(result.ok).toBe(true);
  });

  it("rejects a scope that gives the population as text", () => {
    const bad = {
      ...runsPage,
      result: {
        ...runsPage.result,
        scope: { population: "3", complete: true },
      },
    };
    expect(runs(bad).ok).toBe(false);
  });
});
