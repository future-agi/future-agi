import { describe, expect, it } from "vitest";
import {
  DENY_LIST_KEYS,
  denyListEntries,
  denyListPatch,
  validateDenyEntry,
} from "./denyLists";

const CONFIG = {
  tool_policy: {
    enabled: true,
    default_action: "reject",
    allow: ["search"],
    deny: ["shell", "fs_write"],
  },
  managed_models: {
    enabled: true,
    allow_models: ["gpt-*"],
    deny_models: ["gpt-4o"],
    deny_vendors: ["acme"],
  },
};

describe("deny list helpers", () => {
  it("names the three lists the Deny rules tab links to", () => {
    expect(DENY_LIST_KEYS).toEqual([
      "tool_policy.deny",
      "managed_models.deny_models",
      "managed_models.deny_vendors",
    ]);
  });

  it("reads each list's entries and treats a missing list as empty", () => {
    expect(denyListEntries(CONFIG, "tool_policy.deny")).toEqual([
      "shell",
      "fs_write",
    ]);
    expect(denyListEntries(CONFIG, "managed_models.deny_vendors")).toEqual([
      "acme",
    ]);
    expect(denyListEntries({}, "managed_models.deny_models")).toEqual([]);
    expect(denyListEntries(null, "tool_policy.deny")).toEqual([]);
  });

  it("builds a merge patch for the one list that changed and nothing else", () => {
    expect(
      denyListPatch(CONFIG, "tool_policy.deny", ["shell", "fs_write", "net"]),
    ).toEqual({ tool_policy: { deny: ["shell", "fs_write", "net"] } });
    expect(denyListPatch(CONFIG, "managed_models.deny_models", [])).toEqual({
      managed_models: { deny_models: [] },
    });
  });

  it("builds an empty patch when the list is unchanged", () => {
    expect(
      denyListPatch(CONFIG, "tool_policy.deny", ["shell", "fs_write"]),
    ).toEqual({});
  });

  it("trims an entry and accepts a glob", () => {
    expect(
      validateDenyEntry("  gpt-4*  ", [], "managed_models.deny_models"),
    ).toEqual({ value: "gpt-4*", error: null });
  });

  it("refuses a blank entry", () => {
    const { error } = validateDenyEntry("   ", [], "tool_policy.deny");
    expect(error).toBe("Enter a tool name.");
  });

  it("refuses an entry already in the list, but not the one being edited", () => {
    expect(
      validateDenyEntry("shell", ["shell", "net"], "tool_policy.deny").error,
    ).toBe("shell is already in the list.");
    expect(
      validateDenyEntry("shell", ["shell", "net"], "tool_policy.deny", 0).error,
    ).toBeNull();
  });

  it("refuses whitespace inside an entry", () => {
    expect(validateDenyEntry("my tool", [], "tool_policy.deny").error).toBe(
      "A tool name can't contain spaces.",
    );
    expect(
      validateDenyEntry("a\tb", [], "managed_models.deny_vendors").error,
    ).toBe("A vendor can't contain spaces.");
  });
});
