import { describe, it, expect } from "vitest";
import {
  changeBody,
  draftEmpty,
  draftSummary,
  editValue,
  emptyDraft,
  leftBehindMessage,
  newNameProblem,
  rejectedOnSave,
  removeName,
  savedMessage,
  setLock,
  setValue,
  stillRejected,
  summaryLines,
  undoName,
  withoutSaved,
} from "../agentValues";

const rows = [
  { name: "DB_URL", required: true, madeByEnvironment: false },
  { name: "AGENT_API_TOKEN", required: false, madeByEnvironment: true },
];

describe("agentValues", () => {
  it("keeps a name set or removed, never both", () => {
    let draft = setValue(emptyDraft(), "DB_URL", "pg://x");
    draft = removeName(draft, "DB_URL");
    expect(draft).toEqual({
      set: {},
      remove: ["DB_URL"],
      files: {},
      locks: {},
    });
    draft = setValue(draft, "DB_URL", "pg://y");
    expect(draft).toEqual({
      set: { DB_URL: "pg://y" },
      remove: [],
      files: {},
      locks: {},
    });
    expect(draftEmpty(undoName(draft, "DB_URL"))).toBe(true);
  });

  it("sends only the parts the change has", () => {
    expect(changeBody(removeName(emptyDraft(), "A"))).toEqual({
      kind: "credentials",
      remove_names: ["A"],
    });
    expect(changeBody(setValue(emptyDraft(), "A_KEY", "1"))).toEqual({
      kind: "credentials",
      secret_values: { A_KEY: "1" },
    });
  });

  it("lists the values sent unlocked, by the lock, the stored flag, then the name", () => {
    const stored = [
      { name: "OLD_MODEL", stored: true, secret: true },
      { name: "BASE_URL", stored: true, secret: false, value: "https://a" },
    ];
    let draft = setValue(emptyDraft(), "LIVE_MODEL", "gemini");
    draft = setValue(draft, "AGENTCC_API_KEY", "sk-1");
    draft = setValue(draft, "OLD_MODEL", "gpt");
    expect(changeBody(draft, stored).visible_names).toEqual(["LIVE_MODEL"]);
    draft = setLock(draft, stored[0], false);
    draft = setLock(draft, { name: "LIVE_MODEL" }, true);
    expect(changeBody(draft, stored).visible_names).toEqual(["OLD_MODEL"]);
  });

  it("re-sends a stored visible value locked, and unlocks a stored secret only with a new value", () => {
    const visible = {
      name: "BASE_URL",
      stored: true,
      secret: false,
      value: "https://a",
    };
    const locked = setLock(emptyDraft(), visible, true);
    expect(changeBody(locked, [visible])).toEqual({
      kind: "credentials",
      secret_values: { BASE_URL: "https://a" },
    });
    expect(draftEmpty(setLock(locked, visible, false))).toBe(true);
    const cleared = editValue(emptyDraft(), visible, "");
    expect(cleared.set).toEqual({ BASE_URL: "" });
    expect(draftEmpty(cleared)).toBe(true);
    expect(draftEmpty(editValue(cleared, visible, "https://a"))).toBe(true);
    const secret = { name: "OLD_MODEL", stored: true, secret: true };
    expect(draftEmpty(setLock(emptyDraft(), secret, false))).toBe(true);
  });

  it("says what changes and whether the names change", () => {
    let draft = setValue(emptyDraft(), "NEW", "1");
    draft = setValue(draft, "DB_URL", "2");
    const summary = draftSummary(removeName(draft, "AGENT_API_TOKEN"), rows);
    expect(summary).toEqual({
      added: ["NEW"],
      changed: ["DB_URL"],
      removed: ["AGENT_API_TOKEN"],
      namesChange: true,
      removedRequired: [],
    });
    expect(summaryLines(summary)).toEqual([
      "Adds NEW",
      "Changes DB_URL",
      "Removes AGENT_API_TOKEN",
    ]);
    const rotate = draftSummary(setValue(emptyDraft(), "DB_URL", "3"), rows);
    expect(rotate.namesChange).toBe(false);
  });

  it("keeps what was typed while the save went through", () => {
    const saved = removeName(setValue(emptyDraft(), "A", "1"), "B");
    let draft = setValue(saved, "A", "2");
    draft = removeName(setValue(draft, "C", "3"), "D");
    expect(withoutSaved(draft, saved)).toEqual({
      set: { A: "2", C: "3" },
      remove: ["D"],
      files: {},
      locks: {},
    });
    expect(draftEmpty(withoutSaved(saved, saved))).toBe(true);
  });

  it.each([
    [
      { created: true, version: { id: "v3", version_name_display: "v3" } },
      "v3 saved and is being checked",
    ],
    [
      { created: false, version: { id: "v2", version_name_display: "v2" } },
      "The production version already has exactly these values",
    ],
    [
      { created: false, version: { id: "v1", version_name_display: "v1" } },
      "v1 already has exactly these values and is being checked",
    ],
  ])("says what the save did %#", (data, message) => {
    expect(savedMessage(data, "v2")).toBe(message);
  });

  it("says how many followers are left behind, if any", () => {
    expect(leftBehindMessage(undefined)).toBeNull();
    expect(leftBehindMessage(0)).toBeNull();
    expect(leftBehindMessage(1)).toMatch(/^1 environment that follows/);
    expect(leftBehindMessage(2)).toMatch(/^2 environments that follow /);
  });

  it("names a required value being removed", () => {
    expect(
      draftSummary(removeName(emptyDraft(), "DB_URL"), rows).removedRequired,
    ).toEqual(["DB_URL"]);
  });

  it.each([
    ["", "Enter the variable's name"],
    ["1BAD", "Letters, digits and underscores, not starting with a digit"],
    ["DB_URL", "This agent already has this value; change it in its row"],
    [
      "agent_api_token",
      "The test environment makes this value itself; yours isn't needed",
    ],
    ["NEW_ONE", null],
  ])("checks the new name %j", (name, problem) => {
    expect(
      newNameProblem(name, rows, ["AGENT_API_TOKEN", "agent_api_token"]),
    ).toBe(problem);
  });

  it("holds the rejected names that were in the draft, from either error shape", () => {
    const draft = { set: { DB_URL: "pg://dead", OTHER: "x" }, removed: [] };
    const envelope = {
      response: {
        data: {
          code: "credentials_rejected",
          details: { invalid: ["DB_URL", "NOT_SENT"] },
        },
      },
    };
    const plain = { error: "credentials_rejected", invalid: ["DB_URL"] };

    expect(rejectedOnSave(envelope, draft)).toEqual({ DB_URL: "pg://dead" });
    expect(rejectedOnSave(plain, draft)).toEqual({ DB_URL: "pg://dead" });
    expect(
      rejectedOnSave({ code: "credentials_rejected", details: {} }, draft),
    ).toBeNull();
    expect(
      rejectedOnSave({ code: "managed_by_environment" }, draft),
    ).toBeNull();
  });

  it("stops marking a value rejected once it changes", () => {
    const rejected = { DB_URL: "pg://dead" };

    expect(
      stillRejected(rejected, { set: { DB_URL: "pg://dead" } }, "DB_URL"),
    ).toBe(true);
    expect(
      stillRejected(rejected, { set: { DB_URL: "pg://new" } }, "DB_URL"),
    ).toBe(false);
    expect(stillRejected(rejected, { set: {} }, "OTHER")).toBe(false);
    expect(
      stillRejected(null, { set: { DB_URL: "pg://dead" } }, "DB_URL"),
    ).toBe(false);
  });
});
