import { describe, expect, it } from "vitest";
import { WORKSPACE_RECOVERY_HANDLED } from "src/contexts/workspaceRefusalHold";
import loadErrorDetail from "../loadErrorDetail";

const FALLBACK = "Something went wrong.";

// The shape src/utils/axios.js rejects with: the body's own keys + statusCode.
const rejected = (statusCode, body) => ({ ...body, statusCode });

describe("loadErrorDetail", () => {
  it.each([
    [
      "a harness refusal's message, not its code",
      rejected(409, {
        error: "not_locked",
        message: "This environment has no active lock.",
        retryable: false,
      }),
      "This environment has no active lock.",
    ],
    [
      "a bare detail",
      rejected(400, { detail: "an organization is required" }),
      "an organization is required",
    ],
    [
      "a permission denial",
      rejected(403, {
        code: "permission_denied",
        message: "You do not have access to this workspace.",
      }),
      "You do not have access to this workspace.",
    ],
    [
      "an error that still has its response",
      { response: { status: 404, data: { detail: "Environment not found" } } },
      "Environment not found",
    ],
  ])("shows %s", (_, error, expected) => {
    expect(loadErrorDetail(error, FALLBACK)).toBe(expected);
  });

  it.each([
    ["a server failure", rejected(500, { message: "KeyError: 'org'" })],
    [
      "a stack trace",
      rejected(400, { message: "Traceback (most recent call last)" }),
    ],
    ["query text", rejected(400, { detail: "SELECT id FROM jobs" })],
    ["several lines", rejected(400, { detail: "first\nsecond" })],
    ["field errors with no sentence", rejected(400, { detail: { page: [] } })],
    ["a request with no response", { message: "Network Error" }],
    ["no error", undefined],
  ])("keeps the fallback for %s", (_, error) => {
    expect(loadErrorDetail(error, FALLBACK)).toBe(FALLBACK);
    expect(loadErrorDetail(error)).toBeUndefined();
  });

  it("says the workspace changed when its recovery handles the refusal", () => {
    const error = {
      ...rejected(403, { message: "Workspace unavailable." }),
      handledBy: WORKSPACE_RECOVERY_HANDLED,
    };
    expect(loadErrorDetail(error, FALLBACK)).toBe(
      "Your workspace changed before this loaded.",
    );
  });
});
