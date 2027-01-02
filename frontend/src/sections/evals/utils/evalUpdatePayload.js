import { buildDataInjection } from "src/sections/common/EvalPicker/evalPickerConfigUtils";
import { serializeFewShotExamples } from "../components/FewShotExamplesEditor";
import { isDecisionModel } from "./decisionModels";
import { buildJevMapping, orderChoiceScores } from "./jevMapping";

const PROMPT_GROUP_KEYS = ["instructions", "messages", "template_format"];
const ORDERED_OBJECT_KEYS = new Set(["choice_scores", "jev_mapping"]);

const VERSION_OUTPUT_MAP = {
  "Pass/Fail": "pass_fail",
  score: "percentage",
  numeric: "percentage",
  reason: "percentage",
  choices: "deterministic",
  "": "percentage",
};

const EVAL_TYPE_ID_TO_COL = {
  AgentEvaluator: "agent",
  CustomPromptEvaluator: "llm",
  CustomCodeEval: "code",
};

const nonEmptyRecord = (val) =>
  val && typeof val === "object" && Object.keys(val).length > 0 ? val : null;

const nonEmptyArray = (val) =>
  Array.isArray(val) && val.length > 0 ? val : null;

export const resolveVersionEvalType = (versionToLoad, evalData) => {
  const config =
    versionToLoad?.config_snapshot || versionToLoad?.configSnapshot || {};
  return (
    (typeof config.eval_type_id === "string" &&
      EVAL_TYPE_ID_TO_COL[config.eval_type_id]) ||
    evalData?.eval_type ||
    "llm"
  );
};

export const extractSelectedTools = (tools) => {
  if (Array.isArray(tools)) return tools;
  if (tools && typeof tools === "object") {
    return Object.entries(tools)
      .filter(([, enabled]) => !!enabled)
      .map(([name]) => name);
  }
  return [];
};

export const buildToolsPayload = (selectedTools) =>
  (selectedTools || []).reduce((acc, toolName) => {
    if (toolName) acc[toolName] = true;
    return acc;
  }, {});

export const resolveSummaryType = (summary) => {
  if (summary && typeof summary === "object" && summary.type) {
    return summary.type;
  }
  if (typeof summary === "string" && summary.trim()) return summary;
  return "concise";
};

export const resolveContextOptions = (dataInjection) => {
  if (!dataInjection || typeof dataInjection !== "object") {
    return ["variables_only"];
  }
  const opts = [];
  if (dataInjection.full_row || dataInjection.fullRow) opts.push("dataset_row");
  if (dataInjection.span_context || dataInjection.spanContext)
    opts.push("span_context");
  if (dataInjection.trace_context || dataInjection.traceContext)
    opts.push("trace_context");
  if (dataInjection.session_context || dataInjection.sessionContext)
    opts.push("session_context");
  if (dataInjection.call_context || dataInjection.callContext)
    opts.push("call_context");
  if (opts.length > 0) return opts;
  if (
    dataInjection.variables_only === false ||
    dataInjection.variablesOnly === false
  ) {
    return ["full_row"];
  }
  return ["variables_only"];
};

export const getEvalPromptText = (evalData, config = {}) =>
  evalData?.instructions || config?.rule_prompt || "";

export const deriveChoiceScores = (scored, choices, outputType, labelOrder) => {
  if (scored && Object.keys(scored).length > 0) {
    return orderChoiceScores(scored, labelOrder || choices);
  }
  if (
    outputType === "deterministic" &&
    Array.isArray(choices) &&
    choices.length > 0
  ) {
    const derived = {};
    for (const label of choices) {
      derived[label] = 0.5;
    }
    return derived;
  }
  return {};
};

const deriveMessages = (config, evalType, promptText) => {
  if (Array.isArray(config.messages) && config.messages.length > 0) {
    return config.messages;
  }
  if (evalType === "llm" && promptText) {
    return [{ role: "system", content: promptText }];
  }
  return [{ role: "system", content: "" }];
};

export const deriveEvalFormStateFromRow = (evalData) => {
  const config = evalData?.config || {};
  const evalType = evalData?.eval_type || "llm";
  const isUserEval = evalData?.owner !== "system";
  const promptText = getEvalPromptText(evalData, config);
  const outputType =
    evalData?.output_type || evalData?.output_type_normalized || "pass_fail";

  return {
    evalType,
    templateFormat:
      evalData?.template_format || config.template_format || "mustache",
    instructions: evalType === "code" ? "" : promptText,
    code:
      evalType === "code"
        ? (config.code ||
            evalData?.code ||
            (isUserEval ? evalData?.criteria || evalData?.instructions : "")) ??
          ""
        : "",
    codeLanguage:
      config.language ||
      config.code_language ||
      evalData?.code_language ||
      "python",
    model: config.model || evalData?.model || "turing_large",
    reasoningEffort:
      evalData?.reasoning_effort ??
      config.model_params?.reasoning_effort ??
      config.reasoning_effort ??
      null,
    jevMapping: config.jev_mapping || {},
    outputType,
    passThreshold: evalData?.pass_threshold ?? 0.5,
    choiceScores: deriveChoiceScores(
      evalData?.choice_scores,
      evalData?.choices,
      outputType,
      config.jev_mapping?.choice?.labels || evalData?.choices,
    ),
    multiChoice: evalData?.multi_choice ?? config.multi_choice ?? false,
    checkInternet: config.check_internet ?? false,
    agentMode: config.agent_mode || "agent",
    summaryType: resolveSummaryType(config.summary),
    connectorIds: extractSelectedTools(config.tools),
    knowledgeBaseIds: Array.isArray(config.knowledge_bases)
      ? config.knowledge_bases
      : [],
    contextOptions: resolveContextOptions(config.data_injection),
    errorLocalizerEnabled:
      evalData?.error_localizer_enabled ??
      config.error_localizer_enabled ??
      false,
    messages: deriveMessages(config, evalType, promptText),
    fewShotExamples: config.few_shot_examples || config.fewShotExamples || [],
  };
};

export const deriveEvalFormStateFromVersion = (versionToLoad, evalData) => {
  const config =
    versionToLoad?.config_snapshot || versionToLoad?.configSnapshot || {};
  const evalType = resolveVersionEvalType(versionToLoad, evalData);
  const isUserEval = evalData?.owner !== "system";
  const promptText = versionToLoad?.criteria || config.rule_prompt || "";
  const isDefault = Boolean(
    versionToLoad?.is_default ?? versionToLoad?.isDefault,
  );
  const versionNum =
    versionToLoad?.version_number ?? versionToLoad?.versionNumber;
  const rowMatchesVersion =
    !evalData?.current_version ||
    (versionNum != null && evalData.current_version === `V${versionNum}`);
  // Snapshot columns skip NULL on the server and keep the live row's value
  // even across a rollback to an older pre-snapshot version (including when
  // activating over a working-copy draft).
  const canInheritSnapshotColumns = Boolean(
    isDefault &&
      evalData &&
      (versionToLoad?.activated || !evalData.has_unsaved_changes),
  );
  // Config-held fields are always replaced by config_snapshot on activation;
  // inherit legacy row keys only when evalData already represents this version.
  const inheritLegacyConfigFields = Boolean(
    canInheritSnapshotColumns &&
      !evalData.has_unsaved_changes &&
      rowMatchesVersion,
  );
  const rowConfig = evalData?.config || {};

  const rowOutput = evalData?.output_type || evalData?.output_type_normalized;
  const configOutput = config.output
    ? VERSION_OUTPUT_MAP[config.output] || "percentage"
    : undefined;
  const outputType =
    versionToLoad?.output_type_normalized ||
    (canInheritSnapshotColumns ? rowOutput : undefined) ||
    configOutput ||
    rowOutput ||
    "pass_fail";

  const versionChoiceScores = versionToLoad?.choice_scores;
  const resolvedChoiceScores =
    versionChoiceScores != null
      ? nonEmptyRecord(versionChoiceScores)
      : (canInheritSnapshotColumns
          ? nonEmptyRecord(evalData.choice_scores)
          : null) ||
        nonEmptyRecord(config.choiceScores || config.choice_scores);
  const choices =
    nonEmptyArray(versionToLoad?.choices) ||
    (canInheritSnapshotColumns ? nonEmptyArray(evalData.choices) : null) ||
    nonEmptyArray(config.choices) ||
    undefined;

  const multiChoiceColumn =
    versionToLoad?.multi_choice ??
    (canInheritSnapshotColumns ? evalData.multi_choice : undefined);
  const multiChoiceConfig = config.multiChoice ?? config.multi_choice;

  return {
    evalType,
    templateFormat:
      config.template_format ||
      (inheritLegacyConfigFields
        ? evalData.template_format || rowConfig.template_format
        : undefined) ||
      "mustache",
    instructions: evalType === "code" ? "" : promptText,
    code:
      evalType === "code"
        ? (config.code ||
            (isUserEval ? versionToLoad?.criteria : "") ||
            (inheritLegacyConfigFields
              ? evalData.code ||
                (isUserEval ? evalData.criteria || evalData.instructions : "")
              : "")) ??
          ""
        : "",
    codeLanguage:
      config.language ||
      config.code_language ||
      (inheritLegacyConfigFields ? evalData.code_language : undefined) ||
      "python",
    model:
      config.model ||
      versionToLoad?.model ||
      (canInheritSnapshotColumns ? evalData.model : undefined) ||
      "turing_large",
    reasoningEffort:
      config.model_params?.reasoning_effort ??
      config.reasoning_effort ??
      (canInheritSnapshotColumns ? evalData?.reasoning_effort : undefined) ??
      null,
    jevMapping: config.jev_mapping || {},
    outputType,
    passThreshold:
      versionToLoad?.pass_threshold ??
      (canInheritSnapshotColumns ? evalData.pass_threshold : undefined) ??
      config.passThreshold ??
      config.pass_threshold ??
      0.5,
    choiceScores: deriveChoiceScores(
      resolvedChoiceScores,
      choices,
      outputType,
      config.jev_mapping?.choice?.labels || choices,
    ),
    multiChoice: Boolean(multiChoiceColumn || multiChoiceConfig),
    checkInternet: config.check_internet ?? false,
    agentMode: config.agent_mode || "agent",
    summaryType: resolveSummaryType(config.summary),
    connectorIds: extractSelectedTools(config.tools),
    knowledgeBaseIds: Array.isArray(config.knowledge_bases)
      ? config.knowledge_bases
      : [],
    contextOptions: resolveContextOptions(config.data_injection),
    errorLocalizerEnabled:
      versionToLoad?.error_localizer_enabled ??
      (canInheritSnapshotColumns
        ? evalData.error_localizer_enabled
        : undefined) ??
      config.error_localizer_enabled ??
      false,
    messages: deriveMessages(config, evalType, promptText),
    fewShotExamples: config.few_shot_examples || config.fewShotExamples || [],
  };
};

export const buildEvalUpdatePayload = (
  formState,
  { errorLocalizerAvailable = false, agentEvalLocked = false } = {},
) => {
  const evalType = formState?.evalType || "llm";
  const isJev = isDecisionModel(formState?.model);
  const errorLocalizerActive = Boolean(
    formState?.errorLocalizerEnabled &&
      !agentEvalLocked &&
      errorLocalizerAvailable,
  );
  const choiceScores =
    formState?.choiceScores && Object.keys(formState.choiceScores).length > 0
      ? formState.choiceScores
      : null;

  const payload = {
    instructions:
      evalType === "code" ? undefined : formState?.instructions || undefined,
    code: evalType === "code" ? formState?.code : undefined,
    code_language: evalType === "code" ? formState?.codeLanguage : undefined,
    model: formState?.model,
    ...(evalType !== "code" && formState?.reasoningEffort !== undefined
      ? { reasoning_effort: formState.reasoningEffort ?? null }
      : {}),
    output_type: formState?.outputType,
    pass_threshold: formState?.passThreshold,
    choice_scores: choiceScores,
    multi_choice: formState?.multiChoice,
    check_internet: formState?.checkInternet,
    mode: evalType === "agent" ? formState?.agentMode : undefined,
    tools:
      evalType === "agent"
        ? buildToolsPayload(formState?.connectorIds)
        : undefined,
    knowledge_bases:
      evalType === "agent" ? formState?.knowledgeBaseIds : undefined,
    data_injection:
      evalType === "agent"
        ? buildDataInjection(formState?.contextOptions)
        : undefined,
    summary:
      evalType === "agent"
        ? formState?.summaryType === "custom"
          ? { type: "custom", custom: "" }
          : { type: formState?.summaryType }
        : undefined,
    error_localizer_enabled: errorLocalizerActive,
    template_format: formState?.templateFormat,
    messages: evalType === "llm" ? formState?.messages : undefined,
    few_shot_examples:
      (evalType === "llm" || evalType === "agent") && formState?.fewShotExamples
        ? serializeFewShotExamples(formState.fewShotExamples)
        : undefined,
  };

  if (isJev) {
    payload.jev_mapping = buildJevMapping(
      formState?.outputType,
      formState?.choiceScores || {},
      formState?.jevMapping || {},
    );
  }

  return payload;
};

const arePayloadValuesEqual = (a, b, { orderedKeys = false } = {}) => {
  if (Object.is(a, b)) return true;
  if (a == null || b == null) return false;
  if (typeof a !== typeof b) return false;

  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) {
      return false;
    }
    return a.every((item, idx) =>
      arePayloadValuesEqual(item, b[idx], { orderedKeys }),
    );
  }

  if (typeof a === "object") {
    const entriesA = Object.entries(a).filter(([, v]) => v !== undefined);
    const entriesB = Object.entries(b).filter(([, v]) => v !== undefined);
    if (entriesA.length !== entriesB.length) return false;

    if (orderedKeys) {
      return entriesA.every(
        ([k, v], idx) =>
          entriesB[idx][0] === k &&
          arePayloadValuesEqual(v, entriesB[idx][1], { orderedKeys }),
      );
    }

    const mapB = new Map(entriesB);
    return entriesA.every(
      ([k, v]) =>
        mapB.has(k) && arePayloadValuesEqual(v, mapB.get(k), { orderedKeys }),
    );
  }

  return false;
};

export const diffEvalUpdatePayload = (
  baselinePayload = {},
  currentPayload = {},
  evalType = "llm",
) => {
  const diff = {};
  const groupActive = evalType !== "code";

  if (groupActive) {
    const groupChanged = PROMPT_GROUP_KEYS.some(
      (key) =>
        !arePayloadValuesEqual(baselinePayload[key], currentPayload[key]),
    );
    if (groupChanged) {
      // Backend rebuilds required_keys and auto-context flags only when
      // instructions is present (non-null); blank "" is accepted when
      // non-system messages carry the prompt.
      diff.instructions = currentPayload.instructions ?? "";
      if (currentPayload.messages !== undefined) {
        diff.messages = currentPayload.messages;
      }
      if (currentPayload.template_format !== undefined) {
        diff.template_format = currentPayload.template_format;
      }
    }
  }

  for (const key of Object.keys(currentPayload)) {
    if (groupActive && PROMPT_GROUP_KEYS.includes(key)) continue;
    if (currentPayload[key] === undefined) continue;
    const orderedKeys = ORDERED_OBJECT_KEYS.has(key);
    if (
      !arePayloadValuesEqual(baselinePayload[key], currentPayload[key], {
        orderedKeys,
      })
    ) {
      diff[key] = currentPayload[key];
    }
  }

  return diff;
};

export const reconcileContextOptionsOnRowRefresh = (
  currentContextOptions,
  prevBaselineContextOptions,
  nextBaselineContextOptions,
) => {
  if (!prevBaselineContextOptions || !nextBaselineContextOptions) {
    return currentContextOptions;
  }
  const prevInjection = buildDataInjection(prevBaselineContextOptions);
  const nextInjection = buildDataInjection(nextBaselineContextOptions);
  if (arePayloadValuesEqual(prevInjection, nextInjection)) {
    return currentContextOptions;
  }
  const currentInjection = buildDataInjection(currentContextOptions);
  return arePayloadValuesEqual(currentInjection, prevInjection)
    ? nextBaselineContextOptions
    : currentContextOptions;
};
