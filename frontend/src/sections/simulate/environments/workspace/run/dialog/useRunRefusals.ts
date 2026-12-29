import { useEffect, useRef, useState } from "react";
import { VERSION_PIECES } from "src/api/simulate-environments/versions";
import { RUN_DIALOG_COPY as COPY } from "../../workspace.constants";
import {
  inlineRunError,
  isRunNotCreatedError,
  runLimitRefusal,
  seedRefusal,
} from "../runErrors";
import type { Piece, RunError } from "./runDialog.types";

/**
 * What refused the run, each said once and where it is fixed: under the seed, the credit limit or a version picker,
 * else as the dialog's own error. The last submit's error is dropped once the user changes what it was about.
 */
export default function useRunRefusals({
  error,
  refusedPlan,
  pairChecking,
  liveViewEnabled,
}: {
  // The last submit's.
  error: RunError | null;
  // The plan's, for the versions picked now.
  refusedPlan: RunError | null;
  pairChecking: boolean;
  liveViewEnabled: boolean;
}) {
  const [dismissedError, setDismissedError] = useState<RunError | null>(null);
  // A check of the pair started meanwhile: once Ready to run reads it, it says so, and once the check ends its
  // refusal no longer applies.
  const wasChecking = useRef(false);
  useEffect(() => {
    if (
      wasChecking.current &&
      !pairChecking &&
      error?.error === "pair_validating"
    )
      setDismissedError(error);
    wasChecking.current = pairChecking;
  }, [pairChecking, error]);
  const submitError: RunError | null =
    error &&
    error !== dismissedError &&
    !(pairChecking && error.error === "pair_validating")
      ? inlineRunError(error)
      : null;
  const seedError: string | null = submitError
    ? seedRefusal(submitError)
    : null;
  const limitServerError: string | null = submitError
    ? runLimitRefusal(submitError)
    : null;
  const shownError =
    (seedError || limitServerError ? null : submitError) || refusedPlan;
  const pickerError: Piece | null =
    shownError?.error === "version_not_pickable" &&
    shownError.piece &&
    VERSION_PIECES.includes(shownError.piece)
      ? shownError.piece
      : null;
  const dialogError = shownError && !pickerError ? shownError : null;
  const errorText = shownError
    ? shownError.message ||
      shownError.detail ||
      (COPY.errors as Record<string, string>)[shownError.error ?? ""] ||
      COPY.refused
    : null;

  const notCreatedError =
    liveViewEnabled &&
    error &&
    error !== dismissedError &&
    isRunNotCreatedError(error)
      ? error
      : null;

  return {
    dismissRefusal: () => setDismissedError(error),
    seedError,
    limitServerError,
    pickerError,
    dialogError,
    errorText,
    notCreatedError,
  };
}
