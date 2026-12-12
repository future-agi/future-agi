// Execute Custom Code gating, request payload, timeout field, and error reason.
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { buildDynamicColumns, EXECUTE_CODE_COLUMN_OFFERED } from "../common";
import {
  buildExecuteCodePayload,
  EXECUTE_CODE_TIMEOUT,
} from "../ExecuteCode/executeCodeModel";
import { codeCellReason } from "../ExecuteCode/codeCellReason";
import {
  CODE_COLUMNS_DISABLED_REASON,
  conditionalConfigUsesCode,
  isCodeColumn,
} from "../ExecuteCode/codeDisabled";
import { ExecuteCodeChild } from "../ExecuteCode/ExecuteCode";
import ExecuteCodeTimeoutField from "../ExecuteCode/ExecuteCodeTimeoutField";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const LABEL = "Execute Custom Code";

describe("Execute Custom Code in Add column menu", () => {
  it("is off by default and included only when offered", () => {
    expect(EXECUTE_CODE_COLUMN_OFFERED).toBe(false);
    expect(buildDynamicColumns(true).map((c) => c.label)).toContain(LABEL);
    expect(buildDynamicColumns(false).map((c) => c.label)).not.toContain(LABEL);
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

describe("Execute Custom Code disabled panel and helpers", () => {
  afterEach(cleanup);

  it("returns the short reason for an error cell", () => {
    expect(
      codeCellReason({ status: "error", value_infos: { reason: " Boom\nx " } }),
    ).toBe("Boom");
    expect(
      codeCellReason({
        status: "error",
        value_infos: JSON.stringify({ reason: "Timeout exceeded\nstack" }),
      }),
    ).toBe("Timeout exceeded");
    expect(
      codeCellReason({ status: "pass", value_infos: { reason: "x" } }),
    ).toBe("");
    expect(codeCellReason({ status: "error", value_infos: {} })).toBe("");
  });

  it("identifies code columns and conditional code branches", () => {
    expect(isCodeColumn({ origin_type: "python_code" })).toBe(true);
    expect(isCodeColumn({ originType: "python_code" })).toBe(true);
    expect(isCodeColumn({ origin_type: "run_prompt" })).toBe(false);
    expect(
      conditionalConfigUsesCode([
        { branch_node_config: { type: "extract_code" } },
      ]),
    ).toBe(true);
    expect(
      conditionalConfigUsesCode([{ branchNodeConfig: { type: "api_call" } }]),
    ).toBe(false);
  });

  it("renders the disabled explanation panel and calls onClose", () => {
    const onClose = vi.fn();
    render(React.createElement(ExecuteCodeChild, { onClose }));
    expect(screen.getByTestId("execute-code-disabled")).toBeTruthy();
    expect(screen.getByRole("status").textContent).toBe(
      CODE_COLUMNS_DISABLED_REASON,
    );
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("clamps timeout seconds on blur in ExecuteCodeTimeoutField", () => {
    const onChange = vi.fn();
    render(React.createElement(ExecuteCodeTimeoutField, { value: 99, onChange }));
    const input = screen.getByLabelText("Time limit per cell (seconds)");
    fireEvent.blur(input);
    expect(onChange).toHaveBeenCalledWith(30);
  });
});
