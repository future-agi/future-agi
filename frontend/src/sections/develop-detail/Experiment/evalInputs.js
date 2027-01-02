// What an evaluation reads, for the New experiment wizard: which inputs the
// server requires, and which of them no column (or run output) feeds yet.
import {
  getEvalCode,
  getEvalCodeLanguage,
  getEvalRequiredKeys,
  getEvalType,
} from "src/sections/common/EvalPicker/evalPickerValue";
import { evalDetailQuery } from "src/sections/evals/hooks/useEvalDetail";
import {
  splitCodeEvaluateParams,
  taskCodeInputs,
} from "src/utils/codeEvalParams";
import { REFERENCE_ROLE } from "./readsOnSampleModel";

const templateIdOf = (evalConfig) => evalConfig?.templateId ?? evalConfig?.id;

/**
 * True for an evaluation whose inputs nobody named: a row of the picker's
 * list, which a code evaluation is added straight from. One set up in the
 * picker's form brings its mapping. A composite reads its children's inputs,
 * which only the server knows.
 */
export const needsEvalInputs = (evalConfig) =>
  Boolean(templateIdOf(evalConfig)) &&
  evalConfig.templateType !== "composite" &&
  !evalConfig.requiredKeys?.length &&
  !evalConfig.evalTemplate?.requiredKeys?.length &&
  !Object.keys(evalConfig.mapping ?? {}).length;

/**
 * The inputs a template reads, and which of them may stay without a column.
 *
 * The server saves no required keys for a person's own code evaluation: its
 * inputs are the parameters of its `evaluate(...)`, read here as the editor's
 * mapping form reads them. A parameter other than input, output and expected
 * that has a default may stay without a column.
 */
export function evalInputsOf(template) {
  const saved = getEvalRequiredKeys(template);
  const optionalKeys = template?.config?.optional_keys ?? [];
  if (getEvalType(template) !== "code" || template.owner === "system")
    return { requiredKeys: saved, optionalKeys };
  const code = getEvalCode(template);
  const language = getEvalCodeLanguage(template);
  const { mappingVars, configParams } = splitCodeEvaluateParams(code, language);
  const withDefault = (taskCodeInputs(code, language) ?? [])
    .filter(({ name, required }) => !required && mappingVars.includes(name))
    .map(({ name }) => name);
  return {
    requiredKeys: [
      ...new Set([
        ...mappingVars,
        ...saved.filter((key) => !configParams.includes(key)),
      ]),
    ],
    optionalKeys: [...new Set([...optionalKeys, ...withDefault])],
  };
}

/**
 * The evaluation with its required and optional inputs, read from its
 * template (the picker's own cached detail query). When the read fails the
 * evaluation is returned as it came and the server checks it.
 */
export async function withEvalInputs(queryClient, evalConfig) {
  const id = templateIdOf(evalConfig);
  try {
    const detail = await queryClient.fetchQuery({
      ...evalDetailQuery(id),
      staleTime: 30_000,
    });
    if (!detail) return evalConfig;
    return { ...evalConfig, ...evalInputsOf(detail) };
  } catch {
    return evalConfig;
  }
}

/**
 * The inputs of an evaluation card the server requires and nothing feeds; it
 * refuses an experiment with one ("Missing required mapping keys: …").
 *
 * A card that knows which of its inputs are optional (withEvalInputs) is
 * checked input by input. An older card does not: there only its expected
 * inputs are checked, one mapped is enough, and the server checks the rest.
 */
export function missingEvalInputs(item) {
  const config = item?.config ?? {};
  const mapping = config.mapping ?? item?.mapping ?? {};
  if (Array.isArray(item?.optionalKeys))
    return (item.requiredKeys ?? []).filter(
      (key) => !item.optionalKeys.includes(key) && !mapping[key],
    );
  const optional = config.optional_keys ?? config.optionalKeys ?? [];
  const inputs = Object.keys(mapping).filter(
    (key) => REFERENCE_ROLE.test(key) && !optional.includes(key),
  );
  return inputs.some((key) => mapping[key]) ? [] : inputs;
}

export const isBlankThreshold = (value) =>
  value === null ||
  value === undefined ||
  (typeof value === "string" && value.trim() === "");

export function stripBlankThresholds(obj) {
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) return {};
  const out = {};
  for (const [k, v] of Object.entries(obj)) {
    if ((k === "threshold" || k === "pass_threshold") && isBlankThreshold(v)) {
      continue;
    }
    if (k === "run_config" && v && typeof v === "object" && !Array.isArray(v)) {
      out[k] = stripBlankThresholds(v);
    } else {
      out[k] = v;
    }
  }
  return out;
}
