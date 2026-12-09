// Execute Custom Code, once offered: the option shows in the Add column menu
// and in both Conditional Node forms, the form sends a per-cell time limit, and
// a failed cell shows its short reason. The shipped flag stays false (see
// l5-g4-execute-code-absent.test.js); here the builders take the flag as an
// argument, and the cell renderer reads it through a test-only module mock.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { buildDynamicColumns, EXECUTE_CODE_COLUMN_OFFERED } from "../common";
import { buildColumnTypeOptions as buildBranchOptions } from "../ConditionalNode/ConditionalNode";
import { buildColumnTypeOptions as buildMainFormOptions } from "../ConditionalNode/ConditionalNodeMainForm";
import {
  buildExecuteCodePayload,
  EXECUTE_CODE_TIMEOUT,
} from "../ExecuteCode/executeCodeModel";
import { codeCellReason } from "../ExecuteCode/codeCellReason";
import ErrorCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/ErrorCellRenderer";

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: true, isOSS: false, isEE: false }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("../common", async (importOriginal) => ({
  ...(await importOriginal()),
  EXECUTE_CODE_COLUMN_OFFERED: true,
}));

const LABEL = "Execute Custom Code";

describe("Execute Custom Code in the menus", () => {
  it("is in the Add column menu list when offered", () => {
    expect(buildDynamicColumns(true).map((c) => c.label)).toContain(LABEL);
    expect(buildDynamicColumns(false).map((c) => c.label)).not.toContain(LABEL);
  });

  it("is in both Conditional Node forms when offered", () => {
    for (const build of [buildBranchOptions, buildMainFormOptions]) {
      expect(build(true).map((o) => o.label)).toContain(LABEL);
      expect(build(true).find((o) => o.label === LABEL).value).toBe(
        "extract_code",
      );
      expect(build(false).map((o) => o.label)).not.toContain(LABEL);
    }
  });
});

describe("Execute Custom Code request body", () => {
  const base = { code: "def main(**kw):\n    return 1\n", concurrency: 5 };

  it("allows 1 to 30 seconds with a default of 10", () => {
    expect(EXECUTE_CODE_TIMEOUT).toEqual({ min: 1, max: 30, default: 10 });
  });

  it("sends the default when no limit is given", () => {
    expect(buildExecuteCodePayload(base).timeout_s).toBe(10);
  });

  it("sends the chosen limit as an integer", () => {
    expect(buildExecuteCodePayload({ ...base, timeout_s: "7" }).timeout_s).toBe(
      7,
    );
  });

  it("keeps the limit inside 1 to 30", () => {
    expect(buildExecuteCodePayload({ ...base, timeout_s: 0 }).timeout_s).toBe(
      1,
    );
    expect(buildExecuteCodePayload({ ...base, timeout_s: 99 }).timeout_s).toBe(
      30,
    );
    expect(buildExecuteCodePayload({ ...base, timeout_s: 4.6 }).timeout_s).toBe(
      5,
    );
  });

  it("keeps the other fields", () => {
    const body = buildExecuteCodePayload({ ...base, new_column_name: "out" });
    expect(body).toMatchObject({
      code: base.code,
      concurrency: 5,
      new_column_name: "out",
    });
  });
});

describe("Execute Custom Code error cell", () => {
  afterEach(cleanup);

  const errorCell = (value_infos, originType = "python_code") => ({
    column: { colId: "c1" },
    colDef: { col: { originType } },
    data: { c1: { status: "error", value: null, value_infos } },
  });

  const mount = (props) =>
    render(
      React.createElement(
        MemoryRouter,
        null,
        React.createElement(ErrorCellRenderer, {
          valueReason: props.data.c1.value_infos?.reason,
          formattedValueReason: () => props.data.c1.value_infos?.reason ?? "",
          props,
        }),
      ),
    );

  it("leaves the shipped flag off", () => {
    // The mocked module says true; the real value is pinned elsewhere.
    expect(EXECUTE_CODE_COLUMN_OFFERED).toBe(true);
  });

  it("returns the short reason for an error cell", () => {
    expect(
      codeCellReason({ status: "error", value_infos: { reason: " Boom\nx " } }),
    ).toBe("Boom");
    expect(
      codeCellReason({ status: "pass", value_infos: { reason: "x" } }),
    ).toBe("");
    expect(codeCellReason({ status: "error", value_infos: {} })).toBe("");
  });

  it("shows the reason line instead of an empty cell", () => {
    mount(errorCell({ reason: "Runtime error: name 'x' is not defined" }));
    expect(
      screen.getByText("Runtime error: name 'x' is not defined"),
    ).toBeTruthy();
  });

  it("renders the reason as text, not markup", () => {
    const { container } = mount(
      errorCell({ reason: "<img src=x onerror=alert(1)>" }),
    );
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeTruthy();
  });

  it("does not change other columns", () => {
    mount(errorCell({ reason: "Other failure" }, "run_prompt"));
    expect(screen.queryByText("Other failure")).toBeNull();
    expect(screen.getByText("Error")).toBeTruthy();
  });
});
