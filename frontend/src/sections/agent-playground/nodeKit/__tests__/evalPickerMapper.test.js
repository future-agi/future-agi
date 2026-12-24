import { describe, it, expect } from "vitest";
import {
  evaluatorFromPick,
  keyError,
  keyRulesOf,
  pickerColumnsOf,
  pickerEvalOf,
  slugKey,
  uniqueKey,
} from "../widgets/evalPickerMapper";
import { versionPinOf } from "src/sections/common/EvalPicker/allowNaModel";
import { EVAL_ITEM_SCHEMA } from "./evalFixtures";

const pick = (extra = {}) => ({
  templateId: "tpl-1",
  name: "is_json_21_dec_2026_10_20",
  evalTemplate: { id: "tpl-1", name: "Is JSON" },
  templateType: "single",
  versionPin: "v3",
  mapping: { text: "Answer.response", context: "" },
  model: "turing_large",
  params: {},
  pass_threshold: 0.5,
  knowledge_bases: [],
  tools: {},
  agent_mode: "agent",
  check_internet: false,
  ...extra,
});

describe("evaluatorFromPick", () => {
  it("maps a single eval to the step's evaluator config", () => {
    expect(evaluatorFromPick(pick(), [], EVAL_ITEM_SCHEMA)).toEqual({
      evaluator: {
        key: "is_json",
        eval_template_id: "tpl-1",
        version_number: 3,
        // Cleared mappings are dropped, as every other host does.
        mapping: { text: "Answer.response" },
        model: "turing_large",
        pass_threshold: 0.5,
      },
    });
  });

  it("pins the newest version for Latest, as the other hosts do", () => {
    expect(
      evaluatorFromPick(
        pick({ ...versionPinOf("latest", [{ id: "v5", version_number: 5 }]) }),
      ).evaluator.version_number,
    ).toBe(5);
  });

  it("leaves the version to the server when nothing is picked", () => {
    expect(
      evaluatorFromPick(pick({ versionPin: undefined })).evaluator
        .version_number,
    ).toBeNull();
  });

  it("keeps code params and drops an empty model", () => {
    const { evaluator } = evaluatorFromPick(
      pick({ params: { min_words: 3 }, model: "", pass_threshold: undefined }),
    );
    expect(evaluator.params).toEqual({ min_words: 3 });
    expect(evaluator).not.toHaveProperty("model");
    expect(evaluator).not.toHaveProperty("pass_threshold");
  });

  it("names the key after the eval template, not the picker's dated name", () => {
    expect(evaluatorFromPick(pick(), [], EVAL_ITEM_SCHEMA).evaluator.key).toBe(
      "is_json",
    );
    expect(
      evaluatorFromPick(pick(), ["is_json", "is_json_2"], EVAL_ITEM_SCHEMA)
        .evaluator.key,
    ).toBe("is_json_3");
  });

  it("gives each evaluator a unique, non-reserved key", () => {
    expect(
      evaluatorFromPick(pick(), ["is_json"], EVAL_ITEM_SCHEMA).evaluator.key,
    ).toBe("is_json_2");
    expect(
      evaluatorFromPick(
        pick({ evalTemplate: { name: "Passthrough" } }),
        [],
        EVAL_ITEM_SCHEMA,
      ).evaluator.key,
    ).toBe("passthrough_2");
  });

  it.each([
    [{ templateType: "composite" }, /Composite/],
    [{ knowledge_bases: ["kb-1"] }, /knowledge bases/],
    [{ tools: { web: true } }, /tools/],
    [{ check_internet: true }, /internet search/],
    [{ templateId: undefined }, /Pick an evaluation/],
  ])("refuses what an agent step cannot run: %j", (extra, message) => {
    const result = evaluatorFromPick(pick(extra), [], EVAL_ITEM_SCHEMA);
    expect(result.evaluator).toBeUndefined();
    expect(result.error).toMatch(message);
  });
});

describe("keys", () => {
  it("slugs names to the key shape", () => {
    expect(slugKey("Tone / Politeness!")).toBe("tone_politeness");
    expect(slugKey("123 check")).toBe("eval_123_check");
    expect(slugKey("")).toBe("eval");
    expect(slugKey("x".repeat(60))).toHaveLength(40);
  });

  it("keeps suffixed keys within 40 characters", () => {
    const base = "y".repeat(40);
    expect(uniqueKey(base, [base])).toBe(`${"y".repeat(38)}_2`);
  });

  it("checks a typed key against the served rules", () => {
    const rules = keyRulesOf(EVAL_ITEM_SCHEMA);
    expect(keyError("tone", [], rules)).toBeNull();
    expect(keyError("Tone", [], rules)).toMatch(/lower-case/);
    expect(keyError("passthrough", [], rules)).toMatch(/reserved/);
    expect(keyError("tone", ["tone"], rules)).toMatch(/Another evaluator/);
    expect(keyError("", [], rules)).toMatch(/Name this/);
    // Without served rules only presence and uniqueness are checked here.
    expect(keyError("Tone", [], keyRulesOf(undefined))).toBeNull();
  });
});

describe("pickerColumnsOf", () => {
  it("turns upstream variables into picker columns", () => {
    expect(
      pickerColumnsOf([
        { id: "Answer.response", value: "Answer.response" },
        { id: "question", value: "question" },
        { id: "x" },
      ]),
    ).toEqual([
      { field: "Answer.response", headerName: "Answer.response" },
      { field: "question", headerName: "question" },
    ]);
  });

  it("an edit keeps the evaluator's key whatever the pick is named", () => {
    const { evaluator } = evaluatorFromPick(
      pick({ evalTemplate: { name: "Renamed" } }),
      ["is_json", "kept"],
      EVAL_ITEM_SCHEMA,
      "kept",
    );
    expect(evaluator.key).toBe("kept");
  });

  it("reopens a saved evaluator with its pin, mapping, model and threshold", () => {
    const saved = {
      key: "tone",
      eval_template_id: "tpl-1",
      version_number: 3,
      mapping: { text: "Answer.response" },
      model: "turing_large",
      params: { strict: true },
      pass_threshold: 0.7,
    };
    expect(pickerEvalOf(saved, "Tone")).toEqual({
      id: "tpl-1",
      templateId: "tpl-1",
      template_id: "tpl-1",
      name: "Tone",
      mapping: { text: "Answer.response" },
      model: "turing_large",
      params: { strict: true },
      pass_threshold: 0.7,
      run_config: {
        version_pin: "v3",
        model: "turing_large",
        params: { strict: true },
        pass_threshold: 0.7,
      },
    });
    // The round trip: the pick it reopens maps back to the same evaluator.
    const reopened = pickerEvalOf(saved, "Tone");
    const { evaluator } = evaluatorFromPick(
      pick({
        templateId: reopened.templateId,
        versionPin: reopened.run_config.version_pin,
        mapping: reopened.mapping,
        params: reopened.params,
        pass_threshold: reopened.pass_threshold,
      }),
      ["tone"],
      EVAL_ITEM_SCHEMA,
      "tone",
    );
    expect(evaluator).toEqual(saved);
  });

  it("reopens an unpinned evaluator without a version pin", () => {
    expect(
      pickerEvalOf({
        key: "a",
        eval_template_id: "tpl-1",
        version_number: null,
      }).run_config,
    ).toEqual({});
  });
});
