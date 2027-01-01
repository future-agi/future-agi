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

  it("prefers row columns over conflicting config_snapshot keys when version columns are NULL", () => {
    const staleV2Row = baseLlmRow({
      current_version: "V2",
      has_unsaved_changes: false,
      instructions: "Saved V2: check {{input}}",
      output_type: "deterministic",
      pass_threshold: 0.9,
      multi_choice: true,
      error_localizer_enabled: true,
      choices: ["Yes", "No"],
      choice_scores: { Yes: 1, No: 0 },
      config: {
        output: "choices",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Saved V2: check {{input}}",
      },
    });
    const legacyV1WithConfig = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "turing_large",
      criteria: "Saved V1: check {{input}}",
      output_type_normalized: null,
      pass_threshold: null,
      multi_choice: null,
      error_localizer_enabled: null,
      choice_scores: null,
      choices: [],
      config_snapshot: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Saved V1: check {{input}}",
        pass_threshold: 0.3,
        multi_choice: false,
        error_localizer_enabled: false,
        choice_scores: { A: 1, B: 0 },
      },
    };

    const form = deriveEvalFormStateFromVersion(legacyV1WithConfig, staleV2Row);
    expect(form.outputType).toBe("deterministic");
    expect(form.passThreshold).toBe(0.9);
    expect(form.multiChoice).toBe(true);
    expect(form.errorLocalizerEnabled).toBe(true);
    expect(form.choiceScores).toEqual({ Yes: 1, No: 0 });

    // Server skips NULL columns on activation and keeps live row columns.
    const refetchedRow = baseLlmRow({
      current_version: "V1",
      has_unsaved_changes: false,
      instructions: "Saved V1: check {{input}}",
      output_type: "deterministic",
      pass_threshold: 0.9,
      multi_choice: true,
      error_localizer_enabled: true,
      choices: ["Yes", "No"],
      choice_scores: { Yes: 1, No: 0 },
      config: { ...legacyV1WithConfig.config_snapshot },
    });
    const flags = { errorLocalizerAvailable: true, agentEvalLocked: false };
    expect(
      diffEvalUpdatePayload(
        buildEvalUpdatePayload(deriveEvalFormStateFromRow(refetchedRow), flags),
        buildEvalUpdatePayload(form, flags),
        "llm",
      ),
    ).toEqual({});
  });

  it("prefers non-NULL version columns over conflicting config_snapshot keys and ORs multi_choice with config", () => {
    const staleRow = baseLlmRow({
      current_version: "V2",
      has_unsaved_changes: false,
      output_type: "pass_fail",
      pass_threshold: 0.9,
      multi_choice: false,
      error_localizer_enabled: true,
      choice_scores: { Stale: 1 },
    });
    const versionWithConflictingConfig = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "turing_large",
      criteria: "Saved V1: check {{input}}",
      output_type_normalized: "percentage",
      pass_threshold: 0.4,
      multi_choice: true,
      error_localizer_enabled: false,
      choice_scores: { Good: 1, Bad: 0 },
      config_snapshot: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Saved V1: check {{input}}",
        pass_threshold: 0.8,
        multi_choice: false,
        error_localizer_enabled: true,
        choice_scores: { Old: 1 },
      },
    };

    const form = deriveEvalFormStateFromVersion(
      versionWithConflictingConfig,
      staleRow,
    );
    expect(form.outputType).toBe("percentage");
    expect(form.passThreshold).toBe(0.4);
    expect(form.multiChoice).toBe(true);
    expect(form.errorLocalizerEnabled).toBe(false);
    expect(form.choiceScores).toEqual({ Good: 1, Bad: 0 });

    // Server detail & runtime OR column with config.multi_choice.
    const configTrueMultiChoice = deriveEvalFormStateFromVersion(
      {
        ...versionWithConflictingConfig,
        multi_choice: false,
        config_snapshot: {
          ...versionWithConflictingConfig.config_snapshot,
          multi_choice: true,
        },
      },
      staleRow,
    );
    expect(configTrueMultiChoice.multiChoice).toBe(true);
  });

  it("inherits snapshot columns when activating a NULL-column version over a working-copy draft without bleeding config fields", () => {
    const draftRow = baseLlmRow({
      current_version: "V2",
      has_unsaved_changes: true,
      instructions: "Draft working copy: check {{input}}",
      template_format: "jinja",
      model: "gpt-4o",
      pass_threshold: 0.85,
      multi_choice: true,
      error_localizer_enabled: true,
      config: {
        output: "Pass/Fail",
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Draft working copy: check {{input}}",
        template_format: "jinja",
      },
    });
    const nullColV1 = {
      id: "v1",
      version_number: 1,
      is_default: true,
      model: "",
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

    const activatedForm = deriveEvalFormStateFromVersion(
      { ...nullColV1, activated: true },
      draftRow,
    );
    expect(activatedForm.passThreshold).toBe(0.85);
    expect(activatedForm.multiChoice).toBe(true);
    expect(activatedForm.errorLocalizerEnabled).toBe(true);
    expect(activatedForm.model).toBe("gpt-4o");
    expect(activatedForm.templateFormat).toBe("mustache");

    // Non-activated viewing over a draft row still avoids inheriting draft columns.
    const viewedForm = deriveEvalFormStateFromVersion(nullColV1, draftRow);
    expect(viewedForm.passThreshold).toBe(0.5);
    expect(viewedForm.multiChoice).toBe(false);
    expect(viewedForm.errorLocalizerEnabled).toBe(false);
    expect(viewedForm.model).toBe("turing_large");
  });

  it("derives evalType from config_snapshot.eval_type_id across cross-type rollbacks", () => {
    const staleLlmRow = baseLlmRow({
      current_version: "V2",
      eval_type: "llm",
      instructions: "Saved V2 LLM: {{input}}",
    });
    const codeV1 = {
      id: "v1",
      version_number: 1,
      is_default: true,
      activated: true,
      model: "",
      criteria: "",
      config_snapshot: {
        eval_type_id: "CustomCodeEval",
        code: "def evaluate(**kwargs):\n    return 1.0",
        language: "python",
      },
    };

    const codeForm = deriveEvalFormStateFromVersion(codeV1, staleLlmRow);
    expect(codeForm.evalType).toBe("code");
    expect(codeForm.code).toBe("def evaluate(**kwargs):\n    return 1.0");
    expect(codeForm.instructions).toBe("");
    expect(buildEvalUpdatePayload(codeForm).code).toBe(
      "def evaluate(**kwargs):\n    return 1.0",
    );

    const agentV1 = {
      id: "v1-agent",
      version_number: 1,
      is_default: true,
      activated: true,
      criteria: "Inspect {{input}}",
      config_snapshot: {
        eval_type_id: "AgentEvaluator",
        rule_prompt: "Inspect {{input}}",
      },
    };
    expect(deriveEvalFormStateFromVersion(agentV1, staleLlmRow).evalType).toBe(
      "agent",
    );

    const staleCodeRow = { ...staleLlmRow, eval_type: "code" };
    const llmV1 = {
      id: "v1-llm",
      version_number: 1,
      is_default: true,
      activated: true,
      criteria: "Check {{input}}",
      config_snapshot: {
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Check {{input}}",
      },
    };
    expect(deriveEvalFormStateFromVersion(llmV1, staleCodeRow).evalType).toBe(
      "llm",
    );
  });

  it("reads non-empty version choices and falls back to stale row model, outputType, choice_scores, and choices when version columns are empty", () => {
    const staleRow = baseLlmRow({
      current_version: "V2",
      has_unsaved_changes: false,
      model: "gpt-4o",
      output_type: "deterministic",
      choices: ["RowYes", "RowNo"],
      choice_scores: null,
    });

    const withVersionChoices = {
      id: "v1-choices",
      version_number: 1,
      is_default: true,
      model: "",
      criteria: "Classify {{input}}",
      output_type_normalized: "deterministic",
      choices: ["ColA", "ColB"],
      choice_scores: null,
      config_snapshot: {
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Classify {{input}}",
        choices: ["ConfigA", "ConfigB"],
      },
    };
    const colChoicesForm = deriveEvalFormStateFromVersion(
      withVersionChoices,
      staleRow,
    );
    expect(colChoicesForm.model).toBe("gpt-4o");
    expect(colChoicesForm.choiceScores).toEqual({ ColA: 0.5, ColB: 0.5 });

    const withEmptyVersionChoices = {
      ...withVersionChoices,
      output_type_normalized: null,
      choices: [],
      config_snapshot: {
        eval_type_id: "CustomPromptEvaluator",
        rule_prompt: "Classify {{input}}",
      },
    };
    const rowFallbackForm = deriveEvalFormStateFromVersion(
      withEmptyVersionChoices,
      staleRow,
    );
    expect(rowFallbackForm.outputType).toBe("deterministic");
    expect(rowFallbackForm.model).toBe("gpt-4o");
    expect(rowFallbackForm.choiceScores).toEqual({
      RowYes: 0.5,
      RowNo: 0.5,
    });
  });
});

describe("evalUpdatePayload reasoning_effort (#18566)", () => {
  it("hydrates reasoningEffort from evalData and diffs Auto (null) reset cleanly", () => {
    const base = deriveEvalFormStateFromRow({
      eval_type: "agent",
      model: "claude-opus-4-6",
      reasoning_effort: "high",
      config: { model: "claude-opus-4-6", model_params: { reasoning_effort: "high" } },
    });
    expect(base.reasoningEffort).toBe("high");

    const reset = { ...base, reasoningEffort: null };
    const diff = diffEvalUpdatePayload(
      buildEvalUpdatePayload(base),
      buildEvalUpdatePayload(reset),
      "agent",
    );
    expect(diff).toEqual({ reasoning_effort: null });

    const unchanged = diffEvalUpdatePayload(
      buildEvalUpdatePayload(base),
      buildEvalUpdatePayload(base),
      "agent",
    );
    expect(unchanged).toEqual({});
  });
});
