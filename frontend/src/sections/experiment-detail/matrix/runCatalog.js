// The run records the experiment page holds (its detail read), for the tabs,
// the fix-run banner and the dock under it. Null on every other page.
import { createContext, useContext, useMemo } from "react";
import { refusedTogether } from "./comparableRuns";

export const RunCatalogContext = createContext(null);

/**
 * The records of `runIds` when the analysis read is known to refuse them
 * together (refusedTogether), so no reader sends it; null when it may answer
 * or the page has no record of one of them.
 * @param {string[]} [runIds]
 * @returns {object[]|null}
 */
export function useRefusedRuns(runIds) {
  const catalog = useContext(RunCatalogContext);
  const key = (runIds ?? []).join(",");
  return useMemo(() => {
    if (!catalog || !key) return null;
    const records = key
      .split(",")
      .map((id) => catalog.find((run) => run.run_id === id));
    return records.every(Boolean) && refusedTogether(records) ? records : null;
  }, [catalog, key]);
}
