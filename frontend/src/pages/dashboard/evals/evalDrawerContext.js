import { createContext, useContext, useEffect } from "react";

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
