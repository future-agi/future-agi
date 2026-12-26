import { describe, expect, it } from "vitest";
import {
  approvalForm,
  approvalPatch,
  classifyToolApproval,
} from "./approvalPolicy";

describe("approval policy preserves explicit user choice", () => {
  it("does not silently add a policy to an unconfigured server", () => {
    expect(approvalPatch(approvalForm())).toEqual({ require: "none" });
  });
  it("round-trips selected tools and once-only expiry", () => {
    const policy = {
      require: "listed",
      tools: ["mock/delete_file"],
      validity: "once",
      ttl_seconds: 120,
    };
    expect(approvalPatch(approvalForm(policy))).toEqual(policy);
  });
  it("round-trips a write policy the gateway already stores", () => {
    const policy = {
      require: "write",
      tools: [],
      validity: "once",
      ttl_seconds: 300,
    };
    expect(approvalPatch(approvalForm(policy))).toEqual(policy);
  });
  it.each(["0", "86401", "1.5", "NaN"])("rejects invalid expiry %s", (ttl) => {
    expect(() =>
      approvalPatch({
        require: "listed",
        tools: "mock/*",
        validity: "once",
        ttl,
      }),
    ).toThrow();
  });
});

// The same table as the gateway's TestW5ApprovalPolicy
// (agentcc-gateway/internal/mcp/approval_test.go), so the drawer preview
// makes the decision approvalPolicy makes for each case.
describe("classifyToolApproval matches the gateway decision", () => {
  const T = true;
  const F = false;
  it.each([
    ["listed glob", "listed", undefined, F, T],
    ["default none", "none", undefined, F, F],
    ["untrusted missing", "destructive", undefined, F, T],
    [
      "untrusted destructive false",
      "destructive",
      { destructiveHint: F },
      F,
      T,
    ],
    [
      "untrusted readonly still requires approval",
      "destructive",
      { readOnlyHint: T },
      F,
      T,
    ],
    ["trusted explicit readonly", "destructive", { readOnlyHint: T }, T, F],
    [
      "destructive wins",
      "destructive",
      { readOnlyHint: T, destructiveHint: T },
      F,
      T,
    ],
    ["trusted false", "destructive", { destructiveHint: F }, T, F],
    ["trusted missing defaults destructive", "destructive", undefined, T, T],
    [
      "write blocks harmless non-destructive write on trusted server",
      "write",
      { readOnlyHint: F, destructiveHint: F },
      T,
      T,
    ],
    [
      "write blocks unannotated tool on trusted server",
      "write",
      { destructiveHint: F },
      T,
      T,
    ],
    [
      "write allows explicit readOnly on trusted server",
      "write",
      { readOnlyHint: T, destructiveHint: F },
      T,
      F,
    ],
    [
      "write blocks destructive even with readOnly true",
      "write",
      { readOnlyHint: T, destructiveHint: T },
      T,
      T,
    ],
    [
      "write blocks readOnly on untrusted server",
      "write",
      { readOnlyHint: T, destructiveHint: F },
      F,
      T,
    ],
  ])("%s", (_name, require, annotations, serverTrusted, want) => {
    const decision = classifyToolApproval({
      policy: { require, tools: [require === "listed" ? "mock/*" : "other/*"] },
      tool: { names: ["mock/echo", "mock__echo"], annotations },
      serverTrusted,
    });
    expect(decision.requiresApproval).toBe(want);
  });

  it("names a read held only because its server is unreviewed", () => {
    const decision = classifyToolApproval({
      policy: { require: "destructive" },
      tool: {
        names: ["aws-knowledge/aws___list_regions"],
        annotations: { readOnlyHint: true, destructiveHint: false },
      },
    });
    expect(decision).toEqual({
      requiresApproval: true,
      kind: "unreviewed-read",
      label: "Needs approval (read-only, unreviewed server)",
    });
  });

  it.each(["write", "destructive"])(
    "holds a reading tool that is listed beside %s",
    (require) => {
      const decide = (tools) =>
        classifyToolApproval({
          policy: { require, tools },
          tool: { names: ["mock/echo"], annotations: { readOnlyHint: true } },
          serverTrusted: true,
        }).kind;
      expect(decide(["mock/echo"])).toBe("listed");
      expect(decide([])).toBe("read");
    },
  );

  it("does not hold a tool a listed policy does not name", () => {
    expect(
      classifyToolApproval({
        policy: { require: "listed", tools: ["other/*"] },
        tool: { names: ["mock/echo", "mock__echo"] },
      }).requiresApproval,
    ).toBe(false);
  });
});
