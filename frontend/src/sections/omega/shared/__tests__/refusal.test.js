import { describe, expect, it } from "vitest";

import {
  rawRefusalOf,
  refusalAgentId,
  refusalApprovalId,
  refusalOf,
} from "../refusal";

const R = (code, extra = {}) => ({
  kind: "conflict",
  code,
  cause: "This Observe project is already in another agent.",
  next: "Remove it from the other agent first.",
  retryable: false,
  ...extra,
});

describe("shared refusal reader", () => {
  it("reads an EE refusal under singular detail with its agent id", () => {
    const error = {
      code: "environment_taken",
      detail: { refusal: R("a"), agentId: "ag-1" },
    };
    expect(refusalOf(error)).toMatchObject({ code: "a", retryable: false });
    expect(refusalAgentId(error)).toBe("ag-1");
  });

  it("reads a Core refusal under plural details with its approval id", () => {
    const error = { details: { refusal: R("b"), approvalId: "ap-9" } };
    expect(refusalOf(error)).toMatchObject({ code: "b" });
    expect(refusalApprovalId(error)).toBe("ap-9");
  });

  it("reads the legacy top-level refusal and ids", () => {
    const error = { refusal: R("c"), agentId: "ag-2", approvalId: "ap-2" };
    expect(refusalOf(error)).toMatchObject({ code: "c" });
    expect(refusalAgentId(error)).toBe("ag-2");
    expect(refusalApprovalId(error)).toBe("ap-2");
  });

  it("prefers details, then detail, then the top level", () => {
    const rest = {
      detail: { refusal: R("ee"), agentId: "e", approvalId: "ea" },
      refusal: R("legacy"),
      agentId: "l",
    };
    const all = {
      ...rest,
      details: { refusal: R("core"), agentId: "d", approvalId: "da" },
    };
    expect(refusalOf(all).code).toBe("core");
    expect(refusalAgentId(all)).toBe("d");
    expect(refusalApprovalId(all)).toBe("da");
    expect(refusalOf(rest).code).toBe("ee");
    expect(refusalAgentId(rest)).toBe("e");
    expect(refusalOf({ refusal: R("legacy") }).code).toBe("legacy");
  });

  it("skips a malformed higher source for a plain one below", () => {
    const error = {
      details: { refusal: "nope" },
      detail: { refusal: R("ee") },
    };
    expect(refusalOf(error).code).toBe("ee");
  });

  it("returns null for missing or malformed input", () => {
    for (const value of [
      null,
      undefined,
      "x",
      4,
      [],
      {},
      { detail: { refusal: [] } },
      { details: { refusal: "x" } },
    ]) {
      expect(refusalOf(value)).toBeNull();
      expect(rawRefusalOf(value)).toBeNull();
    }
    expect(refusalAgentId({ detail: { agentId: 5 } })).toBeNull();
    expect(refusalAgentId({ detail: { agentId: "" } })).toBeNull();
    expect(refusalApprovalId({ details: { approvalId: {} } })).toBeNull();
  });

  it("nulls words a customer must not read and keeps retryable strict", () => {
    const out = refusalOf({
      detail: {
        refusal: R("x", {
          cause: "upstream 10.0.0.12 refused",
          next: "ask the operator",
          retryable: "yes",
        }),
      },
    });
    expect(out).toMatchObject({
      code: "x",
      cause: null,
      next: null,
      retryable: false,
    });
    expect(
      refusalOf({ detail: { refusal: R("x", { retryable: true }) } }).retryable,
    ).toBe(true);
  });
});
