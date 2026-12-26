import { useRef, useState } from "react";

type CallFilters = Record<string, unknown>;

/** What one tab opens another tab with. */
export function useTabHandoffs(setTab: (tab: string) => void) {
  // Filters handed to the calls table from elsewhere on the page (an analytics
  // tile, a diagnosis issue). `seq` remounts the table so a repeat hand-off
  // re-applies even after the table's own filters were changed.
  const [tableHandoff, setTableHandoff] = useState<{
    filters: CallFilters;
    seq: number;
  }>({ filters: {}, seq: 0 });
  const openCallsWith = (filters: CallFilters) => {
    setTableHandoff((current) => ({ filters, seq: current.seq + 1 }));
    setTab("tasks");
  };
  // Calls ticked in the table and handed to the Evaluate tab. Each hand-off gets
  // a new seq, so it opens a fresh composer. Cleared once the person leaves that
  // composer; another run is another page (the page is keyed by the run).
  const [askFor, setAskFor] = useState<{
    callIds: string[];
    seq: number;
  } | null>(null);
  const askSeq = useRef(0);
  const askCalls = (callIds: string[]) => {
    askSeq.current += 1;
    setAskFor({ callIds, seq: askSeq.current });
    setTab("evaluate");
  };
  return {
    tableHandoff,
    openCallsWith,
    askFor,
    askCalls,
    clearAskFor: () => setAskFor(null),
  };
}
