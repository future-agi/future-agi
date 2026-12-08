import { useEffect, useRef } from "react";
import axios, { endpoints } from "src/utils/axios";
import useImagineStore from "./useImagineStore";

/**
 * Background analysis for dynamic widgets via REST API + DB polling.
 *
 * Flow:
 * 1. Detect widgets with `dynamicAnalysis` that have no cached result
 * 2. POST /tracer/imagine-analysis/ to trigger background LLM analysis
 * 3. Poll GET /tracer/imagine-analysis/ every 3s until complete
 * 4. Cache results in store (also persisted in DB for reload)
 *
 * This hook is the only automatic sender. `savedViewId` and `projectId` are
 * the calling canvas's own: analysis is stored against a saved view, so an
 * unsaved view runs none, even while another drawer has a saved view open.
 */
export default function useDynamicAnalysis(
  widgets,
  traceData,
  _chatRef,
  traceId,
  { savedViewId = null, projectId = null } = {},
) {
  // The widgets sent and the poll running for the current view, project and
  // trace.
  const triggeredRef = useRef(new Set());
  const triggeredScopeRef = useRef(null);
  const pollIntervalRef = useRef(null);
  const scopeKey = `${savedViewId}::${projectId}::${traceId}`;

  // Start over for another view, project or trace, and stop the poll of the
  // one before (also on unmount). Declared before the trigger effect so it
  // runs first when both do.
  useEffect(() => {
    if (triggeredScopeRef.current !== scopeKey) {
      triggeredScopeRef.current = scopeKey;
      triggeredRef.current = new Set();
    }
    return () => {
      clearInterval(pollIntervalRef.current);
      pollIntervalRef.current = null;
    };
  }, [scopeKey]);

  // Main trigger effect
  useEffect(() => {
    if (!widgets?.length || !traceId || !traceData || !savedViewId) return;

    const scope = { viewId: savedViewId, projectId, traceId };
    const store = useImagineStore.getState();
    const pending = widgets.filter(
      (w) => w.dynamicAnalysis && !store.getAnalysis(scope, w.id),
    );
    if (!pending.length) return;

    const needsRun = pending.filter((w) => !triggeredRef.current.has(w.id));
    if (needsRun.length) {
      needsRun.forEach((w) => triggeredRef.current.add(w.id));
      triggerAnalysis(needsRun, scope);
    }

    // Poll for results, including ones a request sent earlier still awaits.
    startPolling(scope, pollIntervalRef);
  }, [widgets, traceData, traceId, savedViewId, projectId]);
}

// The project in an Observe URL, for a caller that passes none.
function projectIdFromPath() {
  const pathParts = window.location.pathname.split("/");
  const observeIdx = pathParts.indexOf("observe");
  return observeIdx >= 0 ? pathParts[observeIdx + 1] : null;
}

async function triggerAnalysis(widgets, scope) {
  try {
    const response = await axios.post(endpoints.imagineAnalysis.trigger, {
      saved_view_id: scope.viewId,
      trace_id: scope.traceId,
      project_id: scope.projectId || projectIdFromPath(),
      widgets: widgets.map((w) => ({
        widget_id: w.id,
        prompt: w.dynamicAnalysis.prompt,
      })),
    });

    // If any already completed (cached in DB from previous run), store them
    const analyses = response.data?.result?.analyses || [];
    const store = useImagineStore.getState();
    analyses.forEach((a) => {
      if (a.status === "completed" && a.content) {
        store.setAnalysis(scope, a.widgetId || a.widget_id, a.content);
      }
    });
  } catch (err) {
    // eslint-disable-next-line no-console
    console.error("Failed to trigger analysis:", err);
  }
}

function startPolling(scope, intervalRef) {
  if (intervalRef.current) return;

  let failures = 0;
  // Stops this poll only: a reply landing after a switch must not stop the
  // poll of the view opened since.
  const stop = () => {
    clearInterval(intervalId);
    if (intervalRef.current === intervalId) intervalRef.current = null;
  };

  const intervalId = setInterval(async () => {
    try {
      const response = await axios.get(endpoints.imagineAnalysis.poll, {
        params: { saved_view_id: scope.viewId, trace_id: scope.traceId },
      });

      const analyses = response.data?.result?.analyses || [];
      const store = useImagineStore.getState();

      let allDone = true;
      analyses.forEach((a) => {
        const widgetId = a.widgetId || a.widget_id;
        if (a.status === "completed" && a.content) {
          store.setAnalysis(scope, widgetId, a.content);
        } else if (a.status === "failed") {
          store.setAnalysis(
            scope,
            widgetId,
            `*Analysis failed: ${a.error || "Unknown error"}. Click Rerun to retry.*`,
          );
        } else {
          allDone = false;
        }
      });

      if (allDone || analyses.length === 0) stop();

      failures = 0;
    } catch {
      failures++;
      if (failures > 10) stop();
    }
  }, 3000);
  intervalRef.current = intervalId;
}

/**
 * Trigger re-analysis for a single widget (Rerun button). `savedViewId` and
 * `projectId` are the calling canvas's own.
 */
export function runAnalysis(
  widget,
  traceId,
  { savedViewId = null, projectId = null } = {},
) {
  if (!widget?.dynamicAnalysis?.prompt || !traceId) return false;
  // Analysis is stored against a saved view; an unsaved view has none yet.
  if (!savedViewId) return false;

  const scope = { viewId: savedViewId, projectId, traceId };
  // Clear cache so skeleton shows
  useImagineStore.getState().setAnalysis(scope, widget.id, null);

  // Trigger via API
  triggerAnalysis([widget], scope);

  return true;
}
