import { describe, it, expect } from "vitest";
import {
  changeBody,
  draftEmpty,
  draftSummary,
  emptyDraft,
  envValueRows,
  leftBehindMessage,
  newNameProblem,
  rejectedOnSave,
  removeName,
  requiredCount,
  savedMessage,
  setValue,
  stillRejected,
  summaryLines,
  undoName,
  valueChoices,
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
    expect(draft).toEqual({ set: {}, remove: ["DB_URL"], files: {} });
    draft = setValue(draft, "DB_URL", "pg://y");
    expect(draft).toEqual({
      set: { DB_URL: "pg://y" },
      remove: [],
      files: {},
    });
    expect(draftEmpty(undoName(draft, "DB_URL"))).toBe(true);
  });

  it("sends only the parts the change has", () => {
    expect(changeBody(removeName(emptyDraft(), "A"))).toEqual({
      kind: "credentials",
      remove_names: ["A"],
    });
    expect(changeBody(setValue(emptyDraft(), "A", "1"))).toEqual({
      kind: "credentials",
      secret_values: { A: "1" },
    });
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

  describe("one-of groups", () => {
    const PAIR = ["AGENTCC_API_KEY", "OPENAI_API_KEY"];
    const GROUP = { names: PAIR, label: "AGENTCC_API_KEY or OPENAI_API_KEY" };

    it("lists a missing group's names with the group and no plain required flag", () => {
      const listed = envValueRows({
        stored: [{ name: "LOG_LEVEL", required: false }],
        missingRequired: ["DB_URL"],
        requiredChoices: [PAIR],
        missingRequiredChoices: [PAIR],
        draft: emptyDraft(),
      });

      expect(listed.map((row) => row.name)).toEqual([
        "AGENTCC_API_KEY",
        "DB_URL",
        "OPENAI_API_KEY",
        "LOG_LEVEL",
      ]);
      const agentcc = listed.find((row) => row.name === "AGENTCC_API_KEY");
      expect(agentcc).toMatchObject({
        stored: false,
        required: false,
        choice: GROUP,
      });
    });

    it("adds no rows for a group that has a value held", () => {
      const listed = envValueRows({
        stored: [{ name: "OPENAI_API_KEY", required: false }],
        requiredChoices: [PAIR],
        missingRequiredChoices: [],
        draft: emptyDraft(),
      });

      expect(listed.map((row) => row.name)).toEqual(["OPENAI_API_KEY"]);
      expect(listed[0].choice).toEqual(GROUP);
    });

    it("counts a group once and names it while none of its names is set", () => {
      const groups = valueChoices([PAIR], [PAIR]);
      const listed = envValueRows({
        missingRequired: ["DB_URL"],
        requiredChoices: [PAIR],
        missingRequiredChoices: [PAIR],
        draft: emptyDraft(),
      });

      expect(requiredCount(listed, emptyDraft(), groups)).toEqual({
        set: 0,
        total: 2,
        missing: ["DB_URL", "AGENTCC_API_KEY or OPENAI_API_KEY"],
      });

      const typed = setValue(emptyDraft(), "OPENAI_API_KEY", "sk-1");
      expect(requiredCount(listed, typed, groups)).toEqual({
        set: 1,
        total: 2,
        missing: ["DB_URL"],
      });
    });

    it("counts a held group as set until its stored name is removed", () => {
      const groups = valueChoices([PAIR], []);
      const listed = envValueRows({
        stored: [{ name: "OPENAI_API_KEY", required: false }],
        requiredChoices: [PAIR],
        draft: emptyDraft(),
      });

      expect(requiredCount(listed, emptyDraft(), groups)).toEqual({
        set: 1,
        total: 1,
        missing: [],
      });
      expect(
        requiredCount(
          listed,
          removeName(emptyDraft(), "OPENAI_API_KEY"),
          groups,
        ).missing,
      ).toEqual(["AGENTCC_API_KEY or OPENAI_API_KEY"]);
    });

    it("treats absent groups as none", () => {
      expect(valueChoices(undefined, undefined)).toEqual([]);
      expect(
        requiredCount(
          envValueRows({ missingRequired: ["DB_URL"], draft: emptyDraft() }),
          emptyDraft(),
        ),
      ).toEqual({ set: 0, total: 1, missing: ["DB_URL"] });
    });
  });
});
