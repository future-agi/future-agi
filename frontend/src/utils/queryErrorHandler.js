import { enqueueSnackbar } from "notistack";
import {
  isWorkspaceRecoveryHandled,
  keepForUnexplainedRecovery,
} from "src/contexts/workspaceRefusalHold";
import { RESPONSE_CODES } from "./constants";
import {
  getGatewayAuthenticationErrorMessage,
  getRefusalMessage,
  getSafeActionErrorMessage,
} from "./errorUtils";
import {
  MIXED_RUNS_TOAST_KEY,
  MIXED_RUNS_WORDS,
  isMixedRunsRefusal,
} from "./mixedRunsRefusal";
import { isWaitlistedError } from "src/auth/waitlist";

const _extractParts = (result) => {
  if (result == null || result === "") return "";
  if (typeof result === "string") return result;
  if (Array.isArray(result)) {
    return [...new Set(result.map(_extractParts).filter(Boolean))].join(", ");
  }
  if (typeof result === "object") {
    if (result.details && typeof result.details === "object") {
      return _extractParts(result.details);
    }
    return [
      ...new Set(Object.values(result).map(_extractParts).filter(Boolean)),
    ].join(", ");
  }
  return String(result);
};

const extractErrorMessage = (result) =>
  _extractParts(result) || "Something went wrong";

// meta.errorHandled: true, or a function of the error for a caller that
// reports only some failures itself.
const reportedByCaller = (owner, error) => {
  const handled = owner?.options?.meta?.errorHandled;
  return typeof handled === "function" ? handled(error) : Boolean(handled);
};

// The app's QueryCache and MutationCache onError: toasts a failed read or
// write unless its caller reports the failure itself (meta.errorHandled).
export const handleError = (error, variable, context, mutation) => {
  if (error?.statusCode == RESPONSE_CODES.LIMIT_REACHED) return;
  // The axios layer already sends the tab to the waitlist screen.
  if (isWaitlistedError(error)) return;
  if (reportedByCaller(mutation, error) || reportedByCaller(variable, error))
    return;
  // The workspace recovery explains this refusal (one info line). If it ends
  // without a line of its own, the usual toast is shown after all.
  if (isWorkspaceRecoveryHandled(error)) {
    const unhandled = { ...error };
    delete unhandled.handledBy;
    keepForUnexplainedRecovery(() =>
      handleError(unhandled, variable, context, mutation),
    );
    return;
  }
  const gatewayRemedy = getGatewayAuthenticationErrorMessage(error);
  if (gatewayRemedy) {
    enqueueSnackbar(gatewayRemedy, { variant: "error" });
    return;
  }
  // A refusal is FA declining on purpose, not a failure: its cause and next
  // step in a calm (info) toast, once however many reads receive it. The
  // mixed-runs read keeps its toast key, shared with its non-refusal toast.
  const refusal = getRefusalMessage(error);
  if (refusal) {
    enqueueSnackbar(refusal, {
      variant: "info",
      preventDuplicate: true,
      ...(isMixedRunsRefusal(error) && { key: MIXED_RUNS_TOAST_KEY }),
    });
    return;
  }
  // Runs that can't be lined up (different dataset version, trial plan or
  // evaluators): plain words, one toast at a time.
  if (isMixedRunsRefusal(error)) {
    enqueueSnackbar(MIXED_RUNS_WORDS, {
      variant: "error",
      key: MIXED_RUNS_TOAST_KEY,
      preventDuplicate: true,
    });
    return;
  }
  if (
    error?.result &&
    error.statusCode === RESPONSE_CODES.BAD_REQUEST &&
    !mutation &&
    typeof variable?.queryHash === "string" &&
    Array.isArray(variable.queryKey)
  ) {
    const request = error[Symbol.for("futureagi.axios.errorRequest")];
    if (
      request?.method === "get" &&
      /^\/model-hub\/datasets\/[^/]+\/results\/(?:analysis\/)?$/.test(
        request.path,
      )
    ) {
      // Match before display sanitization can replace a validator with a fallback.
      const message = extractErrorMessage(error.result);
      const idOrUuidValidator =
        /\b[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\b|\blegacy:[^\s,;]+|\b(?:expected a uuid|must contain uuids|must be a (?:valid )?uuid)\b/i;
      const lengthValidator = /\bno more than 36 characters\b/i;
      const runField =
        /^(?:runs?|baseline|cand(?:idate)?)(?:[ _-](?:run[ _-])?ids?)?$/i;
      // A generic length error must name a run field in the same validator,
      // not just elsewhere in the request. Flattening drops field-map keys.
      const { details } = error.result;
      const fields =
        details && typeof details === "object" ? details : error.result;
      if (
        idOrUuidValidator.test(message) ||
        (lengthValidator.test(message) &&
          (message
            .split(/[;,]/)
            .some(
              (part) =>
                lengthValidator.test(part) &&
                part.match(/[\w-]+/g)?.some((word) => runField.test(word)),
            ) ||
            (typeof fields === "object" &&
              Object.entries(fields).some(
                ([field, value]) =>
                  runField.test(field) &&
                  lengthValidator.test(_extractParts(value)),
              ))))
      ) {
        enqueueSnackbar(
          "Couldn't open this comparison. Go back to Experiments and pick the runs again.",
          { variant: "error" },
        );
        return;
      }
    }
  }
  if (error?.result) {
    const message = getSafeActionErrorMessage(
      {
        statusCode: error?.statusCode,
        code: error?.code,
        result: extractErrorMessage(error.result),
      },
      "Something went wrong",
    );
    enqueueSnackbar(message, {
      variant: "error",
    });
  }
};
