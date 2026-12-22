import { NODE_KINDS, resolveNodeType, useNodeTypes } from "./registry";

/**
 * presentation.run_output of a run step's node template, or null (override
 * and unknown templates keep the default view).
 */
export default function useRunOutputSpec(templateName) {
  const types = useNodeTypes();
  const entry = resolveNodeType(types, templateName);
  return entry.kind === NODE_KINDS.GENERIC
    ? entry.presentation.run_output
    : null;
}
