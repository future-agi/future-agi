import { describe, expect, it } from "vitest";
import {
  approvalForm,
  approvalPatch,
  classifyToolApproval,
  heldByName,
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
      also_tools: ["mock/read", "mock__get"],
      validity: "once",
      ttl_seconds: 300,
    };
    expect(approvalPatch(approvalForm(policy))).toEqual(policy);
  });
  it("reads the list in the other spelling of the settings API", () => {
    const stored = { require: "write", alsoTools: ["mock/read"] };
    expect(approvalPatch(approvalForm(stored)).also_tools).toEqual([
      "mock/read",
    ]);
    expect(heldByName(stored)).toEqual(["mock/read"]);
  });
  it.each(["write", "destructive"])(
    "does not send a list that %s ignores and the form does not show",
    (require) => {
      const left = {
        require,
        tools: ["mock/*"],
        validity: "once",
        ttl_seconds: 300,
      };
      const form = approvalForm(left);
      expect(form.alsoTools).toBe("");
      const sent = { require, validity: "once", ttl_seconds: 300 };
      expect(approvalPatch(form)).toEqual(sent);
      // The last one taken out of its own list is said.
      const emptied = {
        ...approvalForm({ ...left, also_tools: ["mock/read"] }),
        alsoTools: "",
      };
      expect(approvalPatch(emptied)).toEqual({ ...sent, also_tools: [] });
      expect(() => approvalPatch({ ...form, alsoTools: "read" })).toThrow(
        "server/tool",
      );
    },
  );
  // A saved bundle keeps this policy (agentcc connector_virtual_bundles.py);
  // without an expiry the gateway uses 900 seconds.
  it("keeps the approval for writes of a saved bundle and the gateway's expiry", () => {
    const form = approvalForm({ require: "write", validity: "once" });
    expect(approvalPatch({ ...form, validity: "ttl" })).toEqual({
      require: "write",
      validity: "ttl",
      ttl_seconds: 900,
    });
  });
  it("keeps an expiry that was saved", () => {
    const policy = { require: "write", validity: "once", ttl_seconds: 300 };
    expect(approvalPatch(approvalForm(policy)).ttl_seconds).toBe(300);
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
      policy: { require, tools: ["mock/*"] },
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
          policy: { require, tools: ["mock/*"], also_tools: tools },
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
