import { useEffect, useRef } from "react";
import { useObserveHeader } from "src/sections/project/context/ObserveHeaderContext";

/**
 * Pins the saved-view revision that the editor loaded so a background
 * saved-views list refetch cannot silently advance expected_revision past
 * the user's draft baseline.
 */
export const useLoadedSavedView = (
  activeViewTabId,
  savedViews,
  { liveRevision = false } = {},
) => {
  const loadedViewRef = useRef(null);
  const { registerGetViewRevision } = useObserveHeader();

  const activeSavedView =
    savedViews?.custom_views?.find((v) => v.id === activeViewTabId) ?? null;

  useEffect(() => {
    if (!activeViewTabId) {
      loadedViewRef.current = null;
    } else if (
      activeSavedView &&
      (liveRevision || loadedViewRef.current?.id !== activeViewTabId)
    ) {
      loadedViewRef.current = activeSavedView;
    }
  }, [activeViewTabId, activeSavedView, liveRevision]);

  useEffect(() => {
    registerGetViewRevision?.(() => loadedViewRef.current?.revision ?? null);
    return () => registerGetViewRevision?.(null);
  }, [registerGetViewRevision]);

  return { loadedViewRef, activeSavedView };
};
