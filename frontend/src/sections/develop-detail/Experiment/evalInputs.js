// What an evaluation reads, for the New experiment wizard: which inputs the
// server requires, and which of them no column (or run output) feeds yet.
import { evalDetailQuery } from "src/sections/evals/hooks/useEvalDetail";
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
    return {
      ...evalConfig,
      requiredKeys: detail.required_keys ?? detail.config?.required_keys ?? [],
      optionalKeys: detail.config?.optional_keys ?? [],
    };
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
