import { useEffect, useRef } from "react";
import { MAX_ASK_CALLS } from "src/api/simulate-environments/runAsks";
import type useTraceSelection from "./useTraceSelection";

const askLimitText = (calls: number, what = "") =>
  `A question reads up to ${MAX_ASK_CALLS} calls; ${calls.toLocaleString()} ${what}are selected.`;

// The ticked calls' ids, for a question about them. A scenario row is every
// trial it ran, as a re-run in this run makes them all again. "All matching"
// reads the rows the table never loaded. Past the ask's limit it is held
// back: before reading when the ticked rows already pass it (for "all
// matching", the scenarios alone do: each ran at least once), after reading
// when their trials do.
export default function useAskTickedCalls({
  selection: { selectionKey, callCount, allMatching, readTickedCalls },
  unitPlural,
  onAskCalls,
}: {
  selection: ReturnType<typeof useTraceSelection>;
  unitPlural: string;
  onAskCalls: ((callIds: string[]) => void) | null;
}) {
  // Which selection a read is for: a read that ends after the selection
  // changed, or after the table went away, hands nothing over.
  const selectionReadRef = useRef(0);
  useEffect(() => {
    selectionReadRef.current += 1;
  }, [selectionKey]);
  useEffect(
    () => () => {
      selectionReadRef.current += 1;
    },
    [],
  );

  const askCalls = async () => {
    const read = selectionReadRef.current;
    const stale = () => read !== selectionReadRef.current;
    let callIds: string[];
    try {
      callIds = await readTickedCalls();
    } catch (failure) {
      // A failed read of an earlier selection says nothing about this one.
      if (stale()) return;
      throw failure;
    }
    if (stale()) return;
    if (callIds.length > MAX_ASK_CALLS)
      throw Object.assign(new Error("over the ask limit"), {
        askReason: askLimitText(callIds.length),
      });
    onAskCalls?.(callIds);
  };

  return {
    askCalls: onAskCalls ? askCalls : null,
    askLimitReason:
      callCount > MAX_ASK_CALLS
        ? askLimitText(callCount, allMatching ? `${unitPlural} ` : "")
        : null,
  };
}
