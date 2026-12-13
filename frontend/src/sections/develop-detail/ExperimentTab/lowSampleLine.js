// The small-sample line a headline cell adds to its own tooltip: the cell
// says its sample size in the one tooltip it opens, never in a second one.
import { createContext, useContext } from "react";

export const LowSampleContext = createContext(null);

/** The last tooltip line of a cell resting on few rows, or null. */
export function useLowSampleLine() {
  return useContext(LowSampleContext);
}
