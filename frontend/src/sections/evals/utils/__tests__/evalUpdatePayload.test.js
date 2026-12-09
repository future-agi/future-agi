import { describe, expect, it } from "vitest";
import * as evalUpdatePayload from "../evalUpdatePayload";

const {
  buildEvalUpdatePayload,
  deriveEvalFormStateFromRow,
  deriveEvalFormStateFromVersion,
  diffEvalUpdatePayload,
} = evalUpdatePayload;

const baseLlmRow = (overrides = {}) => ({
  id: "eval-1",
  owner: "user",
  eval_type: "llm",
  instructions: "Check {{input}} for accuracy",
  model: "turing_large",
  output_type: "pass_fail",
  pass_threshold: 0.5,
  choices: ["Passed", "Failed"],
  choice_scores: null,
  multi_choice: false,
  error_localizer_enabled: false,
  has_unsaved_changes: false,
  config: {
    output: "Pass/Fail",
    eval_type_id: "CustomPromptEvaluator",
    required_keys: ["input"],
    rule_prompt: "Check {{input}} for accuracy",
    custom_eval: true,
  },
  ...overrides,
});

describe("evalUpdatePayload", () => {
  it("produces an empty diff when an older LLM template is tested with no edit", () => {
    const row = baseLlmRow();
    const version = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "turing_large",
      criteria: "Check {{input}} for accuracy",
      config_snapshot: { ...row.config },
    };

    const baselineForm = deriveEvalFormStateFromRow(row);
    const currentForm = deriveEvalFormStateFromVersion(version, row);
    const flags = { errorLocalizerAvailable: false, agentEvalLocked: false };

    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baselineForm, flags),
      buildEvalUpdatePayload(currentForm, flags),
      baselineForm.evalType,
    );

    expect(diff).toEqual({});
  });

  it("produces an empty diff on an older deterministic template whose choices lack choice_scores", () => {
    const row = baseLlmRow({
      output_type: "deterministic",
      choices: ["Positive", "Negative"],
      choice_scores: null,
      config: {
        output: "choices",
        eval_type_id: "CustomPromptEvaluator",
        required_keys: ["input"],
        rule_prompt: "Classify {{input}}",
        custom_eval: true,
      },
      instructions: "Classify {{input}}",
    });
    const version = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "turing_large",
      criteria: "Classify {{input}}",
      config_snapshot: { ...row.config },
    };

    const baselineForm = deriveEvalFormStateFromRow(row);
    const currentForm = deriveEvalFormStateFromVersion(version, row);
    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baselineForm),
      buildEvalUpdatePayload(currentForm),
      baselineForm.evalType,
    );

    expect(baselineForm.choiceScores).toEqual({
      Positive: 0.5,
      Negative: 0.5,
    });
    expect(currentForm.choiceScores).toEqual({
      Positive: 0.5,
      Negative: 0.5,
    });
    expect(diff).toEqual({});
  });

  it("preserves legacy template_format and column defaults on default version load", () => {
    const row = baseLlmRow({
      template_format: "jinja",
      pass_threshold: 0.8,
      multi_choice: true,
      error_localizer_enabled: true,
      config: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Check {{input}}",
        template_format: "jinja",
      },
      instructions: "Check {{input}}",
    });
    const legacyVersion = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "turing_large",
      criteria: "Check {{input}}",
      config_snapshot: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Check {{input}}",
      },
    };

    const baselineForm = deriveEvalFormStateFromRow(row);
    const currentForm = deriveEvalFormStateFromVersion(legacyVersion, row);
    const flags = { errorLocalizerAvailable: true, agentEvalLocked: false };

    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baselineForm, flags),
      buildEvalUpdatePayload(currentForm, flags),
      baselineForm.evalType,
    );

    expect(currentForm.templateFormat).toBe("jinja");
    expect(currentForm.passThreshold).toBe(0.8);
    expect(diff).toEqual({});
  });

  it("ignores async capability flips because baseline and current use the same send-time flags", () => {
    const row = baseLlmRow({ error_localizer_enabled: true });
    const form = deriveEvalFormStateFromRow(row);

    const diffBeforeCaps = diffEvalUpdatePayload(
      buildEvalUpdatePayload(form, {
        errorLocalizerAvailable: false,
        agentEvalLocked: false,
      }),
      buildEvalUpdatePayload(form, {
        errorLocalizerAvailable: false,
        agentEvalLocked: false,
      }),
      form.evalType,
    );
    const diffAfterCaps = diffEvalUpdatePayload(
      buildEvalUpdatePayload(form, {
        errorLocalizerAvailable: true,
        agentEvalLocked: false,
      }),
      buildEvalUpdatePayload(form, {
        errorLocalizerAvailable: true,
        agentEvalLocked: false,
      }),
      form.evalType,
    );

    expect(diffBeforeCaps).toEqual({});
    expect(diffAfterCaps).toEqual({});
  });

  it("produces an empty diff on an unedited agent eval with rebuilt tools, data_injection, and summary", () => {
    const row = {
      id: "eval-agent",
      owner: "user",
      eval_type: "agent",
      instructions: "Inspect {{input}}",
      model: "turing_large",
      output_type: "pass_fail",
      pass_threshold: 0.5,
      config: {
        eval_type_id: "AgentEvaluator",
        rule_prompt: "Inspect {{input}}",
        agent_mode: "agent",
        tools: { web_search: true },
        knowledge_bases: ["kb-1"],
        data_injection: { span_context: true },
        summary: { type: "detailed" },
        check_internet: true,
      },
    };
    const form = deriveEvalFormStateFromRow(row);
    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(form),
      buildEvalUpdatePayload({ ...form }),
      form.evalType,
    );

    expect(diff).toEqual({});
  });

  it("sends only the edited graded key and no other key", () => {
    const row = baseLlmRow();
    const baseline = deriveEvalFormStateFromRow(row);
    const edited = { ...baseline, passThreshold: 0.85 };

    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baseline),
      buildEvalUpdatePayload(edited),
      baseline.evalType,
    );

    expect(diff).toEqual({ pass_threshold: 0.85 });
  });

  it("sends only the changed agent field when a tool or summary changes", () => {
    const row = {
      id: "eval-agent",
      owner: "user",
      eval_type: "agent",
      instructions: "Inspect {{input}}",
      model: "turing_large",
      output_type: "pass_fail",
      pass_threshold: 0.5,
      config: {
        eval_type_id: "AgentEvaluator",
        rule_prompt: "Inspect {{input}}",
        agent_mode: "agent",
        tools: {},
        knowledge_bases: [],
        data_injection: { variables_only: true },
        summary: { type: "concise" },
      },
    };
    const baseline = deriveEvalFormStateFromRow(row);
    const edited = { ...baseline, connectorIds: ["connector-1"] };

    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baseline),
      buildEvalUpdatePayload(edited),
      baseline.evalType,
    );

    expect(diff).toEqual({ tools: { "connector-1": true } });
  });

  it("sends instructions, messages, and template_format together when a non-system message adds a variable", () => {
    const row = baseLlmRow({
      config: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Check {{input}} for accuracy",
        messages: [
          { role: "system", content: "Check {{input}} for accuracy" },
          { role: "user", content: "Review this response" },
        ],
      },
    });
    const baseline = deriveEvalFormStateFromRow(row);
    const updatedMessages = [
      { role: "system", content: "Check {{input}} for accuracy" },
      { role: "user", content: "Review against {{extra_var}}" },
    ];
    const edited = { ...baseline, messages: updatedMessages };

    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baseline),
      buildEvalUpdatePayload(edited),
      baseline.evalType,
    );

    expect(diff).toEqual({
      instructions: "Check {{input}} for accuracy",
      messages: updatedMessages,
      template_format: "mustache",
    });
  });

  // Server acceptance pinned by
  // futureagi/model_hub/tests/test_eval_update_saves_version.py::TestBlankInstructionsWithMessages::test_update_blank_instructions_with_user_turn_prompt_rebuilds_required_keys.
  it("keeps empty instructions as an empty string in the prompt group when a user message changes", () => {
    const row = baseLlmRow({
      instructions: "",
      config: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "",
        messages: [{ role: "user", content: "Check {{input}}" }],
      },
    });
    const baseline = deriveEvalFormStateFromRow(row);
    const updatedMessages = [
      { role: "user", content: "Check {{input}} and {{extra}}" },
    ];
    const edited = { ...baseline, messages: updatedMessages };

    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baseline),
      buildEvalUpdatePayload(edited),
      baseline.evalType,
    );

    expect(diff).toEqual({
      instructions: "",
      messages: updatedMessages,
      template_format: "mustache",
    });
  });

  it("sends only the differences from the row when testing from a viewed version over a draft row", () => {
    const draftRow = baseLlmRow({
      instructions: "Draft working copy: check {{input}}",
      pass_threshold: 0.9,
      has_unsaved_changes: true,
      config: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Draft working copy: check {{input}}",
        pass_threshold: 0.9,
      },
    });
    const viewedVersion = {
      id: "v2",
      version_number: 2,
      is_default: true,
      model: "turing_large",
      criteria: "Saved V2: check {{input}}",
      config_snapshot: {
        output: "Pass/Fail",
        model: "turing_large",
        pass_threshold: 0.5,
      },
    };

    const baseline = deriveEvalFormStateFromRow(draftRow);
    const current = deriveEvalFormStateFromVersion(viewedVersion, draftRow);

    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baseline),
      buildEvalUpdatePayload(current),
      baseline.evalType,
    );

    expect(diff).toEqual({
      instructions: "Saved V2: check {{input}}",
      messages: [{ role: "system", content: "Saved V2: check {{input}}" }],
      template_format: "mustache",
      pass_threshold: 0.5,
    });
  });

  it("detects choice_scores label reordering as a diff", () => {
    const row = baseLlmRow({
      output_type: "deterministic",
      choices: ["Alpha", "Beta"],
      choice_scores: { Alpha: 1, Beta: 0 },
      config: {
        output: "choices",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Check {{input}}",
        choice_scores: { Alpha: 1, Beta: 0 },
      },
    });
    const baseline = deriveEvalFormStateFromRow(row);
    const reordered = { ...baseline, choiceScores: { Beta: 0, Alpha: 1 } };

    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baseline),
      buildEvalUpdatePayload(reordered),
      baseline.evalType,
    );

    expect(Object.keys(diff)).toEqual(["choice_scores"]);
    expect(Object.keys(diff.choice_scores)).toEqual(["Beta", "Alpha"]);
  });

  it("sends only code when editing a code eval and omits jev_mapping when switching away from a Jev model", () => {
    const codeRow = {
      id: "eval-code",
      owner: "user",
      eval_type: "code",
      code: "def evaluate(**kwargs):\n    return 1.0",
      code_language: "python",
      model: "",
      output_type: "pass_fail",
      pass_threshold: 0.5,
      config: {
        eval_type_id: "CustomCodeEval",
        code: "def evaluate(**kwargs):\n    return 1.0",
        language: "python",
      },
    };
    const codeBase = deriveEvalFormStateFromRow(codeRow);
    const codeEdited = {
      ...codeBase,
      code: "def evaluate(**kwargs):\n    return 0.0",
    };

    expect(
      diffEvalUpdatePayload(
        buildEvalUpdatePayload(codeBase),
        buildEvalUpdatePayload(codeEdited),
        "code",
      ),
    ).toEqual({ code: "def evaluate(**kwargs):\n    return 0.0" });

    const jevRow = baseLlmRow({
      model: "jev-latest",
      config: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Check {{input}}",
        model: "jev-latest",
        jev_mapping: { predicate: { pass_threshold: 0.5 } },
      },
    });
    const jevBase = deriveEvalFormStateFromRow(jevRow);
    const nonJev = { ...jevBase, model: "gpt-4o" };
    const switchDiff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(jevBase),
      buildEvalUpdatePayload(nonJev),
      "llm",
    );

    expect(switchDiff).toEqual({ model: "gpt-4o" });
    expect("jev_mapping" in switchDiff).toBe(false);
  });

  it("adopts server-merged auto-context flags on row refresh so a second no-edit agent Test sends {}", () => {
    const initialRow = {
      id: "eval-agent-auto",
      owner: "user",
      eval_type: "agent",
      instructions: "Inspect {{input}}",
      model: "turing_large",
      output_type: "pass_fail",
      pass_threshold: 0.5,
      config: {
        eval_type_id: "AgentEvaluator",
        rule_prompt: "Inspect {{input}}",
        agent_mode: "agent",
        tools: {},
        knowledge_bases: [],
        data_injection: { variables_only: true },
        summary: { type: "concise" },
      },
    };
    const baselineBeforeTest = deriveEvalFormStateFromRow(initialRow);
    const editedForm = {
      ...baselineBeforeTest,
      instructions: "Inspect {{row.x}}",
    };

    const firstDiff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baselineBeforeTest),
      buildEvalUpdatePayload(editedForm),
      "agent",
    );
    expect(firstDiff).toEqual({
      instructions: "Inspect {{row.x}}",
      template_format: "mustache",
    });

    // Server merges full_row and drops variables_only on refetch.
    const refetchedRow = {
      ...initialRow,
      instructions: "Inspect {{row.x}}",
      config: {
        ...initialRow.config,
        rule_prompt: "Inspect {{row.x}}",
        data_injection: { full_row: true },
      },
    };
    const nextBaseline = deriveEvalFormStateFromRow(refetchedRow);
    const syncedContextOptions =
      evalUpdatePayload.reconcileContextOptionsOnRowRefresh(
        editedForm.contextOptions,
        editedForm.contextOptions,
        nextBaseline.contextOptions,
      );
    expect(syncedContextOptions).toEqual(["dataset_row"]);

    const secondDiff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(nextBaseline),
      buildEvalUpdatePayload({
        ...editedForm,
        contextOptions: syncedContextOptions,
      }),
      "agent",
    );
    expect(secondDiff).toEqual({});
  });

  it("preserves manual contextOptions edits when a row refresh arrives with different data_injection", () => {
    const preserved = evalUpdatePayload.reconcileContextOptionsOnRowRefresh(
      ["span_context"],
      ["variables_only"],
      ["dataset_row"],
    );
    expect(preserved).toEqual(["span_context"]);
  });

  it("produces an empty diff on an older user code eval whose code lives in criteria without config.code", () => {
    const legacyCode = "def evaluate(**kwargs):\n    return 1.0";
    const row = {
      id: "eval-legacy-code",
      owner: "user",
      eval_type: "code",
      instructions: legacyCode,
      code: null,
      code_language: "python",
      model: "",
      output_type: "pass_fail",
      pass_threshold: 0.5,
      has_unsaved_changes: false,
      config: {
        eval_type_id: "CustomCodeEval",
        language: "python",
      },
    };
    const version = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "",
      criteria: legacyCode,
      config_snapshot: {
        eval_type_id: "CustomCodeEval",
        language: "python",
      },
    };

    const baselineForm = deriveEvalFormStateFromRow(row);
    const versionForm = deriveEvalFormStateFromVersion(version, row);
    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(baselineForm),
      buildEvalUpdatePayload(versionForm),
      "code",
    );

    expect(baselineForm.code).toBe(legacyCode);
    expect(versionForm.code).toBe(legacyCode);
    expect(diff).toEqual({});
  });

  it("does not leak prose criteria into code for system code evals lacking config.code", () => {
    const systemRow = {
      id: "eval-sys-code",
      owner: "system",
      eval_type: "code",
      instructions: "Checks whether the response is valid JSON.",
      code: null,
      code_language: "python",
      model: "",
      output_type: "pass_fail",
      pass_threshold: 0.5,
      has_unsaved_changes: false,
      config: {
        eval_type_id: "CustomCodeEval",
        language: "python",
      },
    };
    const version = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "",
      criteria: "Checks whether the response is valid JSON.",
      config_snapshot: {
        eval_type_id: "CustomCodeEval",
        language: "python",
      },
    };

    expect(deriveEvalFormStateFromRow(systemRow).code).toBe("");
    expect(deriveEvalFormStateFromVersion(version, systemRow).code).toBe("");
  });

  it("falls through an empty-string config.code to filled evalData.code and criteria without diffing", () => {
    const filledCode = "def evaluate(**kwargs):\n    return 1.0";
    const rowWithEvalCode = {
      id: "eval-empty-config-code",
      owner: "user",
      eval_type: "code",
      instructions: filledCode,
      code: filledCode,
      code_language: "python",
      model: "",
      output_type: "pass_fail",
      pass_threshold: 0.5,
      has_unsaved_changes: false,
      config: {
        eval_type_id: "CustomCodeEval",
        code: "",
        language: "python",
      },
    };
    const rowWithCriteriaOnly = {
      ...rowWithEvalCode,
      code: "",
    };
    const version = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "",
      criteria: filledCode,
      config_snapshot: {
        eval_type_id: "CustomCodeEval",
        code: "",
        language: "python",
      },
    };

    for (const row of [rowWithEvalCode, rowWithCriteriaOnly]) {
      const baselineForm = deriveEvalFormStateFromRow(row);
      const versionForm = deriveEvalFormStateFromVersion(version, row);
      expect(baselineForm.code).toBe(filledCode);
      expect(versionForm.code).toBe(filledCode);
      expect(
        diffEvalUpdatePayload(
          buildEvalUpdatePayload(baselineForm),
          buildEvalUpdatePayload(versionForm),
          "code",
        ),
      ).toEqual({});
    }
  });

  it("prefers non-NULL V1 snapshot columns over a stale V2 row and avoids config-held field bleed", () => {
    const staleV2Row = baseLlmRow({
      current_version: "V2",
      has_unsaved_changes: false,
      instructions: "Saved V2: check {{input}}",
      template_format: "jinja",
      output_type: "pass_fail",
      pass_threshold: 0.9,
      multi_choice: true,
      error_localizer_enabled: true,
      config: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Saved V2: check {{input}}",
        template_format: "jinja",
        multi_choice: true,
        error_localizer_enabled: true,
      },
    });
    const v1AsNewDefault = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "turing_large",
      criteria: "Saved V1: check {{input}}",
      output_type_normalized: "percentage",
      pass_threshold: 0.4,
      multi_choice: false,
      error_localizer_enabled: false,
      config_snapshot: {
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Saved V1: check {{input}}",
      },
    };

    const form = deriveEvalFormStateFromVersion(v1AsNewDefault, staleV2Row);
    expect(form.passThreshold).toBe(0.4);
    expect(form.multiChoice).toBe(false);
    expect(form.errorLocalizerEnabled).toBe(false);
    expect(form.outputType).toBe("percentage");
    expect(form.templateFormat).toBe("mustache");

    const refetchedV1Row = baseLlmRow({
      current_version: "V1",
      has_unsaved_changes: false,
      instructions: "Saved V1: check {{input}}",
      template_format: "mustache",
      output_type: "percentage",
      pass_threshold: 0.4,
      multi_choice: false,
      error_localizer_enabled: false,
      config: {
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Saved V1: check {{input}}",
      },
    });
    const flags = { errorLocalizerAvailable: true, agentEvalLocked: false };
    expect(
      diffEvalUpdatePayload(
        buildEvalUpdatePayload(
          deriveEvalFormStateFromRow(refetchedV1Row),
          flags,
        ),
        buildEvalUpdatePayload(form, flags),
        "llm",
      ),
    ).toEqual({});
  });

  it("inherits stale V2 row snapshot columns when a pre-snapshot V1 has NULL columns", () => {
    const staleV2Row = baseLlmRow({
      current_version: "V2",
      has_unsaved_changes: false,
      instructions: "Saved V2: check {{input}}",
      template_format: "jinja",
      pass_threshold: 0.9,
      multi_choice: true,
      error_localizer_enabled: true,
      config: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Saved V2: check {{input}}",
        template_format: "jinja",
      },
    });
    const legacyV1NullCols = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "turing_large",
      criteria: "Saved V1: check {{input}}",
      output_type_normalized: null,
      pass_threshold: null,
      multi_choice: null,
      error_localizer_enabled: null,
      config_snapshot: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Saved V1: check {{input}}",
      },
    };

    const form = deriveEvalFormStateFromVersion(legacyV1NullCols, staleV2Row);
    expect(form.passThreshold).toBe(0.9);
    expect(form.multiChoice).toBe(true);
    expect(form.errorLocalizerEnabled).toBe(true);
    expect(form.templateFormat).toBe("mustache");
  });

  it("preserves legacy V1 row columns and config fields when current_version already matches V1", () => {
    const cleanV1Row = baseLlmRow({
      current_version: "V1",
      has_unsaved_changes: false,
      instructions: "Classify {{input}}",
      template_format: "jinja",
      output_type: "deterministic",
      choices: ["Positive", "Negative"],
      choice_scores: null,
      error_localizer_enabled: true,
      config: {
        output: "choices",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Classify {{input}}",
        template_format: "jinja",
      },
    });
    const legacyV1 = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "turing_large",
      criteria: "Classify {{input}}",
      error_localizer_enabled: null,
      config_snapshot: {
        output: "choices",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Classify {{input}}",
      },
    };

    const flags = { errorLocalizerAvailable: true, agentEvalLocked: false };
    const baselineForm = deriveEvalFormStateFromRow(cleanV1Row);
    const currentForm = deriveEvalFormStateFromVersion(legacyV1, cleanV1Row);
    expect(currentForm.templateFormat).toBe("jinja");
    expect(currentForm.errorLocalizerEnabled).toBe(true);
    expect(currentForm.choiceScores).toEqual({ Positive: 0.5, Negative: 0.5 });
    expect(
      diffEvalUpdatePayload(
        buildEvalUpdatePayload(baselineForm, flags),
        buildEvalUpdatePayload(currentForm, flags),
        "llm",
      ),
    ).toEqual({});
  });
});
