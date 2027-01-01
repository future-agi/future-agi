import { createContext, useContext, useEffect } from "react";

// Links the full-page create and detail views to the Evals page around them,
// which asks before unsaved changes are lost. The names date from when these
// views opened in a side drawer.
export const EvalDrawerContext = createContext(null);

export function useEvalDrawerDirty(isDirty) {
  const ctx = useContext(EvalDrawerContext);
  const setDrawerDirty = ctx?.setDrawerDirty;

  useEffect(() => {
    if (!setDrawerDirty) return undefined;
    setDrawerDirty(Boolean(isDirty));
    return () => setDrawerDirty(false);
  }, [isDirty, setDrawerDirty]);
}

/** Goes back to the evals list, asking first when there are unsaved changes.
 * Undefined outside the Evals page. */
export function useEvalRequestClose() {
  return useContext(EvalDrawerContext)?.requestCloseDrawer;
}
