import { describe, expect, it } from "vitest";

import {
  missingRequired,
  runCaution,
  toolAccess,
  toolRunAvailability,
} from "../tool-form";

// What the Try a tool picker says about each tool, and what it asks before a
// run: the access badge, the caution for a tool that changes data or waits
// for an approval, and why Run waits for the form.
describe("a tool's access", () => {
  it("is Blocked or Needs approval by the access the server card stores", () => {
    expect(toolAccess({ listed: { access: "denied" } }).label).toBe("Blocked");
    expect(toolAccess({ listed: { access: "excluded" } }).label).toBe(
      "Blocked",
    );
    expect(toolAccess({ listed: { access: "approval_required" } }).label).toBe(
      "Needs approval",
    );
  });

  it("falls back to the catalog's posture with no server card entry", () => {
    expect(
      toolAccess({
        declared: { gateway_posture: "deny", reason: "write_tool" },
      }).label,
    ).toBe("Blocked");
    expect(
      toolAccess({
        declared: { gateway_posture: "allow", reason: "approval_required" },
      }).label,
    ).toBe("Needs approval");
  });

  it("is Read or Write by what the tool does, from the catalog or its hints", () => {
    const allowed = { access: "allowed" };
    expect(
      toolAccess({ listed: allowed, declared: { read_only: true } }).label,
    ).toBe("Read");
    expect(
      toolAccess({ listed: allowed, declared: { read_only: false } }).label,
    ).toBe("Write");
    expect(
      toolAccess({ listed: allowed, annotations: { readOnlyHint: true } })
        .label,
    ).toBe("Read");
    expect(
      toolAccess({
        listed: allowed,
        annotations: { readOnlyHint: true, destructiveHint: true },
      }),
    ).toMatchObject({ label: "Write", destructive: true });
    expect(toolAccess({ listed: allowed }).label).toBe("Allowed");
  });

  it("uses account tool hints without mistaking absent policy for a block", () => {
    expect(toolAccess({ declared: { read_only: true } })).toMatchObject({
      label: "Read",
    });
    expect(toolAccess({ declared: { destructive: true } })).toMatchObject({
      label: "Write",
      destructive: true,
    });
    expect(toolAccess({ declared: { name: "echo" } })).toBeNull();
  });

  it("uses a real catalog rule when the server entry contains only metadata", () => {
    expect(
      toolAccess({
        listed: { name: "save" },
        declared: { gateway_posture: "allow", reason: "approval_required" },
      }),
    ).toMatchObject({ label: "Needs approval" });
  });

  it("says nothing with nothing to go on", () => {
    expect(toolAccess({})).toBeNull();
    expect(toolAccess()).toBeNull();
  });
});

describe("the caution before a run", () => {
  it("names data loss and the approval for a destructive tool that needs one", () => {
    const access = toolAccess({
      listed: { access: "approval_required" },
      declared: { destructive: true },
    });
    expect(runCaution(access, "delete_file", "E2E Echo")).toBe(
      "delete_file can delete or overwrite data in E2E Echo, and the gateway asks for an approval before it runs.",
    );
  });

  it("names the approval alone, or the data loss alone", () => {
    expect(
      runCaution(
        toolAccess({ listed: { access: "approval_required" } }),
        "send",
        "Mail",
      ),
    ).toBe("For send, the gateway asks for an approval before it runs.");
    expect(
      runCaution(
        toolAccess({
          listed: { access: "allowed" },
          declared: { destructive: true },
        }),
        "drop",
        "DB",
      ),
    ).toBe("drop can delete or overwrite data in DB.");
  });

  it("is none for a tool that reads", () => {
    expect(
      runCaution(
        toolAccess({
          listed: { access: "allowed" },
          declared: { read_only: true },
        }),
        "get",
        "App",
      ),
    ).toBeNull();
    expect(runCaution(null, "get", "App")).toBeNull();
  });
});

describe("why Run waits", () => {
  const fields = [
    { name: "text", label: "text", kind: "string", required: true },
    { name: "path", label: "Path", kind: "string", required: true },
    { name: "loud", label: "loud", kind: "boolean", required: true },
    { name: "note", label: "note", kind: "string", required: false },
  ];

  it("names every required field still empty", () => {
    expect(missingRequired(fields, { text: " ", path: "" })).toBe(
      "Fill in text and Path to run.",
    );
    expect(missingRequired(fields, { text: "a", path: "" })).toBe(
      "Fill in Path to run.",
    );
  });

  it("is nothing once each has a value", () => {
    expect(missingRequired(fields, { text: "a", path: "b" })).toBeNull();
    expect(missingRequired(null, {})).toBeNull();
  });
});

it("distinguishes no runner, unknown policy and a known refusal", () => {
  expect(
    toolRunAvailability({ canRun: false, listed: { access: "allowed" } }),
  ).toBe("no_runner");
  expect(
    toolRunAvailability({ canRun: true, annotations: { readOnlyHint: true } }),
  ).toBe("policy_unknown");
  expect(
    toolRunAvailability({ canRun: true, listed: { access: "denied" } }),
  ).toBe("blocked");
  expect(
    toolRunAvailability({
      canRun: true,
      listed: { access: "approval_required" },
    }),
  ).toBe("approval");
});
