// Execute Custom Code stays out until its backend capability is available.
// Expression additionally follows launch route admission; the full UI keeps it.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { madeRealPathTemplates } from "src/launch/madeReal";

const EXPRESSION_PATH =
  "/model-hub/develops/{dataset_id}/add_expression_column/";

describe.each([
  { mode: "full UI", launch: false },
  { mode: "launch", launch: true },
])("Add column menu in $mode", ({ launch }) => {
  let catalog;
  let expressionColumnOffered;
  let setLaunchOverrideForTest;

  beforeEach(async () => {
    // The catalogue is built at import time, so set this module instance's
    // launch state before loading it, rather than reusing a cached full UI.
    vi.resetModules();
    ({ setLaunchOverrideForTest } = await import("src/launch/launchSwitch"));
    setLaunchOverrideForTest({ showUnreleased: false, launch });
    catalog = await import("../common");
    ({ expressionColumnOffered } = await import(
      "../Expression/expressionColumnModel"
    ));
  });

  afterEach(() => {
    setLaunchOverrideForTest(null);
    vi.resetModules();
  });

  it("does not offer Execute Custom Code", () => {
    expect(catalog.EXECUTE_CODE_COLUMN_OFFERED).toBe(false);
    const text = JSON.stringify(catalog.DynamicColumns);
    expect(text).not.toMatch(/Execute Custom Code|executeCustomCode|python/i);
  });

  it("offers the exact dynamic types admitted by this build", () => {
    const expressionOn =
      !launch || madeRealPathTemplates().has(EXPRESSION_PATH);
    expect(expressionColumnOffered()).toBe(expressionOn);
    expect(catalog.DynamicColumns.map((c) => c.label)).toEqual([
      "Run Prompt",
      "Retrieval",
      "Extract Entities",
      "Extract a JSON Key",
      "Classification",
      "API Calls",
      "Conditional Node",
      ...(expressionOn ? ["Expression"] : []),
    ]);
  });

  it("keeps Expression unavailable when its capability is absent", () => {
    expect(expressionColumnOffered(false)).toBe(false);
  });

  it("Save offers the three re-run scopes", () => {
    expect(catalog.RERUN_SCOPES.map((s) => s.value)).toEqual([
      "all",
      "changed",
      "failed",
    ]);
  });
});
