import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import {
  evalInputsOf,
  missingEvalInputs,
  needsEvalInputs,
  withEvalInputs,
} from "../evalInputs";
import { evaluationIssues } from "../stepIssues";
import { autoMapEvalKeys } from "../variableMapping";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

const COLUMNS = [
  { id: "c-q", name: "question" },
  { id: "c-e", name: "expected", role: "expected" },
];

describe("an evaluation's inputs in the experiment wizard", () => {
  beforeEach(() => vi.clearAllMocks());

  it("reads them for a row of the list, which names none", async () => {
    // eval-templates/list/ answers no required keys; one_line reads `text`.
    const row = { id: "tpl", name: "one_line", requiredKeys: [], config: {} };
    expect(needsEvalInputs(row)).toBe(true);
    axios.get.mockResolvedValue({
      data: {
        result: {
          required_keys: ["text"],
          config: { optional_keys: ["context"] },
        },
      },
    });
    const client = new QueryClient();
    expect(await withEvalInputs(client, row)).toMatchObject({
      requiredKeys: ["text"],
      optionalKeys: ["context"],
    });
  });

  it("asks nothing when the inputs are known, or only the server knows them", () => {
    expect(needsEvalInputs({ id: "t", requiredKeys: ["output"] })).toBe(false);
    expect(needsEvalInputs({ id: "t", mapping: { text: "output" } })).toBe(
      false,
    );
    expect(needsEvalInputs({ id: "t", templateType: "composite" })).toBe(false);
  });

  it("adds the evaluation as it came when the read fails", async () => {
    axios.get.mockRejectedValue(new Error("down"));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const row = { id: "tpl", name: "one_line" };
    expect(await withEvalInputs(client, row)).toBe(row);
  });

  it("maps the scored text to the run's output, unless a column has its name", () => {
    expect(autoMapEvalKeys(["text"], COLUMNS)).toEqual({ text: "output" });
    expect(autoMapEvalKeys(["hypothesis", "reference"], COLUMNS)).toEqual({
      hypothesis: "output",
      reference: "c-e",
    });
    expect(
      autoMapEvalKeys(["text"], [...COLUMNS, { id: "c-t", name: "text" }]),
    ).toEqual({ text: "c-t" });
    expect(autoMapEvalKeys(["input", "query"], COLUMNS)).toEqual({
      input: "c-q",
      query: "c-q",
    });
  });

  it("holds Run for every required input without a column", () => {
    const item = {
      name: "Groundedness",
      requiredKeys: ["output", "input", "context"],
      optionalKeys: ["input"],
      config: { mapping: { output: "output", context: null } },
    };
    expect(missingEvalInputs(item)).toEqual(["context"]);
    expect(evaluationIssues({ userEvalMetrics: [item] })).toEqual([
      "Groundedness: choose a column for context",
    ]);
    const mapped = {
      ...item,
      config: { mapping: { output: "output", context: "c-q" } },
    };
    expect(evaluationIssues({ userEvalMetrics: [mapped] })).toEqual([]);
  });
});

describe("the inputs of a person's own code evaluation", () => {
  // The server saves none for it (required_keys: []).
  const template = (code, extra = {}) => ({
    eval_type: "code",
    owner: "user",
    code,
    code_language: "python",
    required_keys: [],
    config: { code, language: "python", required_keys: [] },
    ...extra,
  });

  it("are the parameters of its evaluate()", async () => {
    const code =
      "def evaluate(output=None, expected=None, **kwargs):\n    return 1";
    axios.get.mockResolvedValue({ data: { result: template(code) } });
    const row = { id: "tpl", name: "mine", evalType: "code", requiredKeys: [] };
    expect(needsEvalInputs(row)).toBe(true);
    const read = await withEvalInputs(new QueryClient(), row);
    expect(read).toMatchObject({
      requiredKeys: ["output", "expected"],
      optionalKeys: [],
    });
    expect(autoMapEvalKeys(read.requiredKeys, COLUMNS)).toEqual({
      output: "output",
      expected: "c-e",
    });
  });

  it("leave out context and fixed settings, and may skip one with a default", () => {
    expect(
      evalInputsOf(
        template(
          "def evaluate(input, output, source=None, context=None, limit=5):\n    return 1",
          { required_keys: ["output", "limit"] },
        ),
      ),
    ).toEqual({
      requiredKeys: ["input", "output", "source"],
      optionalKeys: ["source"],
    });
  });

  it("are read from JavaScript too", () => {
    const code =
      "function evaluate({ output, expected, ...rest }) { return 1; }";
    expect(
      evalInputsOf(template(code, { config: { code, language: "javascript" } }))
        .requiredKeys,
    ).toEqual(["output", "expected"]);
  });

  it("stay the saved ones when the code names none", () => {
    const code = "def evaluate(**kwargs):\n    return 1";
    expect(evalInputsOf(template(code)).requiredKeys).toEqual([]);
    expect(
      evalInputsOf(template(code, { required_keys: ["output"] })).requiredKeys,
    ).toEqual(["output"]);
  });

  it("are the saved ones for a built-in, whose signature is the same for all", () => {
    expect(
      evalInputsOf(
        template("def evaluate(input, output, expected, context): ...", {
          owner: "system",
          required_keys: ["text"],
        }),
      ).requiredKeys,
    ).toEqual(["text"]);
  });
});
