import { describe, expect, it } from "vitest";
import { FIX, checkFix } from "../preflightFixes";

const SYNC = { kind: "sync", label: "Sync" };
const blocked = { name: "version", status: "blocked", message: "v2 blocked" };
const ctx = (version, extra = {}) => ({
  versionId: "v2",
  version: version && { id: "v2", label: "v2", ...version },
  newVersion: SYNC,
  hasOtherVersion: false,
  keysShown: true,
  rejected: [],
  ...extra,
});

describe("checkFix", () => {
  it.each([
    ["unchecked version", { check: null }, FIX.NEW_VERSION],
    ["agent not connected", { check: "passed" }, FIX.AGENTS],
    [
      "missing credentials",
      {
        check: "failed",
        checkFailure: {
          code: "credentials_missing",
          retryable: false,
          missing: ["OPENAI_API_KEY"],
          invalid: [],
        },
      },
      FIX.KEYS,
    ],
    [
      "unsupported agent",
      {
        check: "failed",
        checkFailure: { code: "agent_type_unsupported", retryable: false },
      },
      null,
    ],
    [
      "expired upload",
      {
        check: "failed",
        checkFailure: { code: "archive_unreadable", retryable: false },
      },
      FIX.NEW_VERSION,
    ],
  ])("%s", (_name, version, action) => {
    expect(checkFix(blocked, ctx(version)).action).toBe(action);
  });

  it("waits on a version still being checked", () => {
    const fix = checkFix(
      { name: "version", status: "in_progress", message: "x" },
      ctx({ check: "pending" }),
    );
    expect(fix).toEqual({
      text: "v2 is still being checked. This updates on its own.",
      action: null,
    });
  });

  it("waits on a version another environment is still reading", () => {
    const fix = checkFix(
      { name: "version", status: "in_progress", message: "x" },
      ctx({
        check: "passed",
        readingEnvironment: { id: "env-1", name: "Checkout read" },
      }),
    );
    expect(fix).toEqual({
      text: 'v2 is still being read for the environment "Checkout read". This updates on its own.',
      action: null,
    });
  });

  it("says an unchecked version has no checked settings", () => {
    expect(checkFix(blocked, ctx({ check: null }))).toEqual({
      text: "v2 has no checked settings to build from, so it can't be built. Make a new version.",
      action: FIX.NEW_VERSION,
    });
  });

  it("waits on a version an environment outside the workspace is still reading", () => {
    const fix = checkFix(
      { name: "version", status: "in_progress", message: "x" },
      ctx({
        check: "passed",
        readingEnvironment: { id: null, name: null },
      }),
    );
    expect(fix).toEqual({
      text: "v2 is still being read for another environment in your organization. This updates on its own.",
      action: null,
    });
  });

  it("only points below when the keys form is shown", () => {
    const failure = {
      code: "credentials_missing",
      retryable: false,
      missing: ["OPENAI_API_KEY"],
      invalid: [],
    };
    const text = (keysShown) =>
      checkFix(
        blocked,
        ctx({ check: "failed", checkFailure: failure }, { keysShown }),
      ).text;
    expect(text(true)).toBe(
      "v2 has no value for OPENAI_API_KEY. Add it below.",
    );
    expect(text(false)).toBe("v2 has no value for OPENAI_API_KEY.");
  });

  it("says who to contact for a check it doesn't know", () => {
    expect(
      checkFix(
        { name: "new_thing", status: "blocked", message: "Broke" },
        ctx(),
      ),
    ).toEqual({
      text: "Broke. If this keeps happening, contact support.",
      action: null,
    });
  });

  it.each([
    ["passed", FIX.CONFIRM],
    ["pending", null],
    ["failed", null],
    [null, null],
  ])("for the found check on a version that is %s", (check, action) => {
    const found = {
      name: "found_check",
      status: "pending",
      message: "check what we found",
    };
    expect(checkFix(found, ctx({ check })).action).toBe(action);
  });
});
