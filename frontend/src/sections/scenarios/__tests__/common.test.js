import { describe, it, expect } from "vitest";
import {
  CreateScenarioDefaultValues,
  CreateScenarioType,
  CreateScenarioValidationSchema,
  SourceType,
} from "../common";

// Messages the create form shows under "No. of scenarios" for a given count.
// The rest of the default form is incomplete (no source, no name), so only
// the issues on this one field are read.
const noOfRowsErrors = (noOfRows) => {
  const result = CreateScenarioValidationSchema.safeParse({
    ...CreateScenarioDefaultValues,
    noOfRows,
  });
  if (result.success) return [];
  return result.error.issues
    .filter((issue) => issue.path[0] === "noOfRows")
    .map((issue) => issue.message);
};

describe("Create scenario: No. of scenarios validation", () => {
  it("asks for at least 10 scenarios in plain words", () => {
    expect(noOfRowsErrors(3)).toEqual(["Enter at least 10 scenarios"]);
  });

  it("asks for 20,000 scenarios or fewer in plain words", () => {
    expect(noOfRowsErrors(20001)).toEqual(["Enter 20,000 scenarios or fewer"]);
  });

  // Guard: the rule itself is unchanged (holds at the base too).
  it("still accepts 10 and 20,000", () => {
    expect(noOfRowsErrors(10)).toEqual([]);
    expect(noOfRowsErrors(20000)).toEqual([]);
  });
});

// Messages the create form shows under the upload box on the "Upload script"
// and "Call / Chat SOP" tabs. Only the issues on that one field are read.
const fileErrors = (kind, field, value) => {
  const result = CreateScenarioValidationSchema.safeParse({
    ...CreateScenarioDefaultValues,
    kind,
    config: { [field]: value },
  });
  if (result.success) return [];
  return result.error.issues
    .filter((issue) => issue.path.join(".") === `config.${field}`)
    .map((issue) => issue.message);
};

describe("Create scenario: script and SOP file validation", () => {
  const { SCRIPT, SOP } = CreateScenarioType;

  // "" is the value the tab starts with; null is what the trash icon sets.
  it("asks for a script file in plain words when none was uploaded", () => {
    expect(fileErrors(SCRIPT, "scriptUrl", "")).toEqual([
      "Upload a script file",
    ]);
  });

  it("asks for a script file in plain words after the file is removed", () => {
    expect(fileErrors(SCRIPT, "scriptUrl", null)).toEqual([
      "Upload a script file",
    ]);
  });

  it("asks for an SOP file in plain words when none was uploaded", () => {
    expect(fileErrors(SOP, "sopUrl", "")).toEqual(["Upload an SOP file"]);
  });

  it("asks for an SOP file in plain words after the file is removed", () => {
    expect(fileErrors(SOP, "sopUrl", null)).toEqual(["Upload an SOP file"]);
  });

  // Guard: an uploaded file still passes (holds at the base too).
  it("still accepts an uploaded file", () => {
    const file = new File(["hello"], "notes.txt", { type: "text/plain" });
    const upload = { file, name: file.name, size: file.size };
    expect(fileErrors(SCRIPT, "scriptUrl", upload)).toEqual([]);
    expect(fileErrors(SOP, "sopUrl", upload)).toEqual([]);
  });
});

// Regression tests for issue #1389:
// Scenario name/description must be trimmed of leading/trailing whitespace and
// a whitespace-only name must be rejected by the required check.
describe("CreateScenarioValidationSchema whitespace handling", () => {
  const validScenario = {
    kind: CreateScenarioType.GRAPH,
    sourceType: SourceType.PROMPT,
    sourceId: "src-1",
    name: "test",
    description: "desc",
    promptTemplateId: "pt-1",
    promptVersionId: "pv-1",
    customInstructionDisabled: true,
    noOfRows: 20,
    addPersonaAutomatically: true,
    columns: [],
    personas: [],
    config: { graph: {}, generateGraph: false },
  };

  it("trims surrounding whitespace from name and description", async () => {
    const result = await CreateScenarioValidationSchema.safeParseAsync({
      ...validScenario,
      name: "  test  ",
      description: "  desc  ",
    });
    expect(result.success).toBe(true);
    expect(result.data.name).toBe("test");
    expect(result.data.description).toBe("desc");
  });

  it("preserves interior spaces in name", async () => {
    const result = await CreateScenarioValidationSchema.safeParseAsync({
      ...validScenario,
      name: "hello world",
    });
    expect(result.success).toBe(true);
    expect(result.data.name).toBe("hello world");
  });

  it("rejects whitespace-only name", async () => {
    const result = await CreateScenarioValidationSchema.safeParseAsync({
      ...validScenario,
      name: "   ",
    });
    expect(result.success).toBe(false);
  });
});
