import { describe, expect, it } from "vitest";

import {
  HELD_FOR_APPROVAL,
  approvalHrefOf,
  callOutcomeOf,
  isHeldForApproval,
} from "./toolCalls";

// A call the approval gate held reads "Held for approval" (amber), never a
// red "Denied"; a call really refused stays denied.
describe("held for approval", () => {
  it("names a call the gate held by its own outcome", () => {
    const call = { outcome: "denied", error_code: "approval_required" };
    expect(isHeldForApproval(call)).toBe(true);
    expect(callOutcomeOf(call)).toEqual({
      value: "held_for_approval",
      label: "Held for approval",
      tone: "warning",
    });
    expect(HELD_FOR_APPROVAL.tone).toBe("warning");
  });

  it("reads the error class when the record has no code", () => {
    expect(
      isHeldForApproval({
        outcome: "denied",
        error_class: "approval_required",
      }),
    ).toBe(true);
  });

  it("keeps a really denied call denied", () => {
    const denied = { outcome: "denied", error_code: "tool_budget_exhausted" };
    expect(isHeldForApproval(denied)).toBe(false);
    expect(callOutcomeOf(denied).label).toBe("Denied");
    expect(callOutcomeOf(denied).tone).toBe("error");
    // A retry whose approval does not fit the call was refused, not held.
    const mismatch = {
      outcome: "denied",
      error_code: "approval_mismatch",
      error_class: "approval_required",
    };
    expect(isHeldForApproval(mismatch)).toBe(false);
    expect(callOutcomeOf(mismatch).label).toBe("Denied");
  });

  it("keeps an admin's Try a tool denied: no approval is opened for it", () => {
    const tryTool = {
      outcome: "denied",
      error_code: "approval_required",
      principal_kind: "admin",
    };
    expect(isHeldForApproval(tryTool)).toBe(false);
    expect(callOutcomeOf(tryTool).label).toBe("Denied");
    expect(isHeldForApproval({ ...tryTool, principal_kind: "key" })).toBe(true);
  });

  it("leaves other outcomes as they were", () => {
    expect(callOutcomeOf({ outcome: "success" }).label).toBe("Success");
    expect(
      callOutcomeOf({ outcome: "error", error_code: "approval_required" })
        .label,
    ).toBe("Error");
    expect(callOutcomeOf(undefined).label).toBe("Unknown");
  });
});

const base = "/dashboard/gateway/mcp";
const held = { outcome: "denied", error_code: "approval_required" };
const uuid = "b0146c19-54ff-4a36-ad4b-12ddae4fb089";
const opaqueId = "aB3_-".repeat(30);

const withOutcomeId = (approval_id) => ({
  ...held,
  outcomes: { approval: { approval_id, status: "pending" } },
});

describe("review approval destinations", () => {
  it.each([
    ["slash", "a".repeat(16) + "/x"],
    ["space", "a".repeat(16) + " x"],
    ["ampersand", "a".repeat(16) + "&x"],
    ["percent", "a".repeat(16) + "%x"],
    ["angle bracket", "a".repeat(16) + "<x"],
    // eslint-disable-next-line no-script-url -- Invalid approval ID fixture.
    ["scheme", "javascript:example"],
    ["15 characters", "a".repeat(15)],
    ["513 characters", "a".repeat(513)],
    ["non-string", 1234567890123456],
  ])("omits a link for a malformed id: %s", (_, id) => {
    expect(approvalHrefOf(withOutcomeId(id), base)).toBeNull();
    expect(approvalHrefOf({ ...held, approval_id: id }, base)).toBeNull();
  });

  it.each([
    ["a UUID", uuid],
    ["an opaque gateway id", opaqueId],
  ])("links to %s using the encoded query param", (_, id) => {
    expect(approvalHrefOf(withOutcomeId(id), base)).toBe(
      `${base}?tab=approvals&approval=${encodeURIComponent(id)}`,
    );
  });

  it("links only an approval the server resolved, never a bare stored reference", () => {
    expect(
      approvalHrefOf({ ...withOutcomeId(uuid), approval_id: opaqueId }, base),
    ).toBe(`${base}?tab=approvals&approval=${uuid}`);
    expect(approvalHrefOf({ ...held, approval_id: opaqueId }, base)).toBeNull();
    expect(
      approvalHrefOf(
        {
          ...held,
          outcomes: { approval: { approval_id: uuid, status: null } },
        },
        base,
      ),
    ).toBeNull();
  });

  it("omits the link when the call names no approval", () => {
    expect(approvalHrefOf(held, base)).toBeNull();
  });

  it("omits the link when the call was not held, even with an id", () => {
    expect(
      approvalHrefOf({ ...withOutcomeId(uuid), outcome: "success" }, base),
    ).toBeNull();
  });
});
