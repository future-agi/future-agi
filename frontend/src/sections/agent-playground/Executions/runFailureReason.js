import { EXECUTION_STATUS } from "../utils/workflowExecution";

// The run's own message when only its steps know what went wrong.
const GENERIC_RUN_ERROR = /^one or more nodes failed\.?$/i;
// A step skipped because of another step: a consequence, never the reason.
const CONSEQUENCE =
  /^(upstream node \S+ is (failed|skipped)\b|upstream dependency failed$|branch not taken$)/i;

const textOf = (message) => message?.trim() || null;
const hasFailed = (status) =>
  [EXECUTION_STATUS.FAILED, EXECUTION_STATUS.ERROR].includes(
    status?.toLowerCase(),
  );

const stepReasons = (run) =>
  (run?.nodes ?? []).flatMap((node) => {
    const { status, error_message: message } = node.node_execution ?? {};
    const skipped = status?.toLowerCase() === EXECUTION_STATUS.SKIPPED;
    if (!skipped && !hasFailed(status)) return [];
    // A sub-agent step only says that its run failed; its own steps say why.
    const inner = stepReasons(node.sub_graph);
    if (inner.length) return inner;
    const reason = textOf(message);
    return reason && !(skipped && CONSEQUENCE.test(reason)) ? [reason] : [];
  });

/**
 * Why a run failed: its own message, or its steps' messages when its own is
 * missing or generic. Null for a run that did not fail or gave no reason.
 */
export const runFailureReason = (run) => {
  if (!hasFailed(run?.status)) return null;
  const own = textOf(run.error_message);
  if (own && !GENERIC_RUN_ERROR.test(own)) return own;
  return [...new Set(stepReasons(run))].join("; ") || own;
};
