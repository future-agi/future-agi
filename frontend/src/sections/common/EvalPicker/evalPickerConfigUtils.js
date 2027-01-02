import { buildCompositeChildConfigs } from "src/sections/evals/Helpers/compositeRuntimeConfig";
import { isDecisionModel } from "src/sections/evals/utils/decisionModels";
import { evalDisplayName } from "src/sections/develop-detail/Experiment/variableMapping";

const OUTPUT_TYPE_CONFIG_MAP = {
  pass_fail: "Pass/Fail",
  percentage: "score",
  deterministic: "choices",
};

const ROW_TYPE_CONTEXT_OPTIONS = {
  spans: ["span_context"],
  traces: ["trace_context"],
  sessions: ["session_context"],
  voiceCalls: ["call_context"],
};

const EVAL_NAME_MAX_LENGTH = 50;

// The name an experiment's new eval starts with: the one the experiment wizard
// saves for the same template ("task_completion" -> "Task completion"), so runs
// scored by either line up. A name in use gets the wizard's _v2, _v3, ...
// Names are matched exactly, as the server matches them.
export const defaultExperimentEvalName = (templateName, takenNames = []) => {
  const base = evalDisplayName(String(templateName ?? "").trim());
  const taken = new Set(takenNames);
  let name = base.slice(0, EVAL_NAME_MAX_LENGTH).trimEnd();
  for (let version = 2; taken.has(name); version += 1) {
    const suffix = `_v${version}`;
    name = `${base.slice(0, EVAL_NAME_MAX_LENGTH - suffix.length).trimEnd()}${suffix}`;
  }
  return name;
};

export const contextOptionsForRowType = (rowType) =>
  ROW_TYPE_CONTEXT_OPTIONS[rowType] || null;

// A UI convenience only: the server owns this rule (`takes_call_context`) and
// drops a call context a decision-model eval cannot run with. Only an agent
// eval that does not run on a decision model reads context options.
export const takesContextOptions = (evalType, model) =>
  evalType === "agent" &&
  !isDecisionModel(model) &&
  !(typeof model === "string" && model.toLowerCase().startsWith("jev-"));

// The host's default context (a harness run ticks call context) for a new
// eval that reads it; any other eval starts without it.
export const hostContextDefaults = (defaults, evalType, model) =>
  Array.isArray(defaults) && takesContextOptions(evalType, model)
    ? defaults
    : [];

// The context options a new eval is saved with: a host default never goes to
// an eval that cannot read it, even when its type or model changed after the
// default was ticked. Without host defaults the options go as they are.
export const sendableContextOptions = (options, defaults, evalType, model) => {
  if (
    !Array.isArray(defaults) ||
    defaults.length === 0 ||
    takesContextOptions(evalType, model)
  ) {
    return options;
  }
  const kept = (options || []).filter((o) => !defaults.includes(o));
  return kept.length > 0 ? kept : ["variables_only"];
};

// Maps the UI's contextOptions array to the BE's data_injection flag dict.
// Any non-default option must land as its own flag — collapsing every
// non-default selection to { full_row: true } silently drops span / trace /
// session / call context choices.
export const buildDataInjection = (contextOptions = []) => {
  if (
    contextOptions.length === 0 ||
    (contextOptions.length === 1 && contextOptions[0] === "variables_only")
  ) {
    return { variables_only: true };
  }
  const flags = {};
  if (contextOptions.includes("dataset_row")) flags.full_row = true;
  if (contextOptions.includes("full_row")) flags.full_row = true;
  if (contextOptions.includes("span_context")) flags.span_context = true;
  if (contextOptions.includes("trace_context")) flags.trace_context = true;
  if (contextOptions.includes("session_context")) flags.session_context = true;
  if (contextOptions.includes("call_context")) flags.call_context = true;
  return Object.keys(flags).length > 0 ? flags : { full_row: true };
};

export {
  STANDARD_MAPPING_VARS,
  extractCodeEvaluateParams,
  mergeCodeFunctionParamsSchema,
  splitCodeEvaluateParams,
} from "src/utils/codeEvalParams";

export const hasNonEmptyPromptMessage = (messages = []) =>
  messages.some((message) => {
    if (!["system", "user"].includes(message?.role)) return false;

    const normalizedContent = String(message?.content || "")
      .replace(/<[^>]*>/g, " ")
      .replace(/&nbsp;/gi, " ")
      .trim();

    return normalizedContent.length > 0;
  });

export const templatePassThreshold = (template) =>
  template?.config?.pass_threshold ?? template?.pass_threshold ?? 0.5;

export const buildEvalTemplateConfig = ({
  baseConfig = {},
  evalType,
  instructions,
  code,
  codeLanguage,
  messages = [],
  fewShotExamples = [],
  outputType,
  passThreshold,
  choiceScores,
  multiChoice,
  templateFormat,
}) => {
  const nextConfig = {
    ...baseConfig,
    rule_prompt: evalType === "code" ? "" : instructions,
    output: OUTPUT_TYPE_CONFIG_MAP[outputType] || baseConfig?.output,
    pass_threshold: passThreshold,
    template_format: templateFormat,
  };

  if (evalType === "code") {
    nextConfig.code = code;
    nextConfig.language = codeLanguage;
  }

  if (evalType === "llm") {
    nextConfig.messages = messages;

    if (fewShotExamples.length > 0) {
      nextConfig.few_shot_examples = fewShotExamples;
    } else {
      delete nextConfig.few_shot_examples;
    }
  }

  if (choiceScores && Object.keys(choiceScores).length > 0) {
    nextConfig.choice_scores = choiceScores;
  } else {
    delete nextConfig.choice_scores;
  }

  // Persist multi_choice into the runtime config so the dataset eval snapshot
  // (UserEvalMetric.config) carries it — the feedback get_template endpoint
  // reads multi_choice from that snapshot, not the template.
  if (multiChoice !== undefined) {
    nextConfig.multi_choice = Boolean(multiChoice);
  }

  return nextConfig;
};

export const buildCompositeSourceModeProps = ({
  isComposite,
  fullEval,
  compositeDetail,
  compositeChildWeights = {},
}) => {
  if (!isComposite) {
    return { isComposite: false };
  }

  const children = Array.isArray(compositeDetail?.children)
    ? compositeDetail.children
    : [];

  if (children.length === 0) {
    return { isComposite: true };
  }

  const baseWeights = children.reduce((acc, child) => {
    if (child?.child_id) {
      acc[child.child_id] = child.weight ?? 1;
    }
    return acc;
  }, {});

  const mergedWeights = {
    ...baseWeights,
    ...(compositeChildWeights || {}),
  };

  return {
    isComposite: true,
    compositeAdhocConfig: {
      child_template_ids: children.map((child) => child.child_id),
      child_configs: buildCompositeChildConfigs(children),
      aggregation_enabled:
        compositeDetail?.aggregation_enabled ??
        fullEval?.aggregation_enabled ??
        true,
      aggregation_function:
        compositeDetail?.aggregation_function ||
        fullEval?.aggregation_function ||
        "weighted_avg",
      composite_child_axis:
        compositeDetail?.composite_child_axis ||
        fullEval?.composite_child_axis ||
        "",
      child_weights:
        Object.keys(mergedWeights).length > 0 ? mergedWeights : null,
      pass_threshold:
        compositeDetail?.pass_threshold ?? fullEval?.pass_threshold ?? 0.5,
    },
  };
};

export const getSourceModeVariables = ({
  isComposite,
  variables = [],
  compositeUnionKeys = [],
}) => (isComposite ? compositeUnionKeys : variables);
