import { useState } from "react";
import { enqueueSnackbar } from "notistack";
import {
  extractErrorMessage,
  useAddQueuePairs,
} from "src/api/annotation-queues/annotation-queues";
import { SOURCE_OPTIONS, shortId } from "../constants";

// The sources of a pair, as every way to add one sends them.

export const PAIR_SOURCE_OPTIONS = [
  ...SOURCE_OPTIONS,
  { value: "prototype_run", label: "Prototype Run" },
];

// An id of these is unique in its project only, so it is sent with one.
export const PROJECT_SOURCE_TYPES = new Set([
  "trace",
  "observation_span",
  "trace_session",
]);

export const toPairSource = ({ sourceType, sourceId, projectId }) => ({
  source_type: sourceType,
  source_id: String(sourceId).trim(),
  ...(projectId && PROJECT_SOURCE_TYPES.has(sourceType)
    ? { project_id: String(projectId).trim() }
    : {}),
});

export const isSamePairSource = (a, b) =>
  a.source_type === b.source_type &&
  a.source_id === b.source_id &&
  (a.project_id || "") === (b.project_id || "");

export const pairSourceTypeLabel = (sourceType) =>
  PAIR_SOURCE_OPTIONS.find(({ value }) => value === sourceType)?.label ||
  sourceType ||
  "Source";

export const pairSourceLabel = (source) =>
  `${pairSourceTypeLabel(source?.source_type)} ${shortId(source?.source_id)}`;

/** Adds one pair and says what the server did with it. */
export function useAddPair({ queueId, onAdded }) {
  const [error, setError] = useState("");
  const { mutate, isPending } = useAddQueuePairs();

  const addPair = (sourceA, sourceB) => {
    if (isPending) return;
    setError("");
    mutate(
      { queueId, pairs: [{ source_a: sourceA, source_b: sourceB }] },
      {
        onSuccess: (response) => {
          const result = response?.data?.result || response?.data || {};
          if (result.added > 0) {
            enqueueSnackbar("Pair added to queue", { variant: "success" });
            onAdded?.();
            return;
          }
          setError(
            result.duplicates > 0
              ? "This pair is already in the queue."
              : "The pair was not added. Please try again.",
          );
        },
        onError: (failure) =>
          setError(
            extractErrorMessage(
              failure,
              "Could not add this pair. Check the sources and try again.",
            ),
          ),
      },
    );
  };

  return { addPair, isPending, error, clearError: () => setError("") };
}
