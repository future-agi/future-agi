import { useCallback, useEffect, useRef } from "react";
import axios, { endpoints } from "src/utils/axios";
import useImagineStore, { analysisKey } from "./useImagineStore";

const failedAnalysisText = (analysis) => {
  const error = analysis.error || "Unknown error";
  const retry = /403|forbidden/i.test(String(error))
    ? ""
    : " Click Rerun to retry.";
  return `*Analysis failed: ${error}.${retry}*`;
};

const triggerFailureText = (error) => {
  const status =
    typeof error?.statusCode === "number"
      ? error.statusCode
      : error?.response?.status;
  if (status === 403) {
    return "*Analysis failed: This request was refused because it is not authorized.*";
  }
  if (status) {
    return `*Analysis failed: The analysis request failed with status ${status}.*`;
  }
  return "*Analysis failed: The analysis request could not be completed.*";
};

/**
 * Background analysis for dynamic widgets via REST API + DB polling.
 *
 * Flow:
 * 1. Detect widgets with `dynamicAnalysis` that have no cached result
 * 2. POST /tracer/imagine-analysis/ to trigger background LLM analysis
 * 3. Poll GET /tracer/imagine-analysis/ every 3s until complete
 * 4. Cache results in store (also persisted in DB for reload)
 *
 * Analysis runs only under the canvas's own saved view, with the project the
 * caller passed. A view that is not saved yet runs none.
 */
export default function useDynamicAnalysis(
  widgets,
  traceData,
  { traceId, projectId, savedViewId },
) {
  const triggeredRef = useRef(new Set());
  const analysisInFlightRef = useRef(new Set());
  const pollIntervalRef = useRef(null);
  const mountedRef = useRef(true);

  // Requests and polling belong to one saved view on one trace: start over
  // when either changes. Declared before the trigger so it never clears a
  // request the trigger has just started.
  const scope = `${savedViewId}::${traceId}`;
  const scopeRef = useRef(scope);
  useEffect(() => {
    if (scope === scopeRef.current) return;
    scopeRef.current = scope;
    triggeredRef.current.clear();
    analysisInFlightRef.current.clear();
    if (pollIntervalRef.current) {
      clearInterval(pollIntervalRef.current);
      pollIntervalRef.current = null;
    }
  }, [scope]);

  // Main trigger effect
  useEffect(() => {
    if (!widgets?.length || !traceId || !traceData || !savedViewId) return;

    const store = useImagineStore.getState();

    const needsRun = widgets.filter((w) => {
      if (!w.dynamicAnalysis) return false;
      if (store.getAnalysis(savedViewId, traceId, w.id)) return false;
      if (triggeredRef.current.has(analysisKey(savedViewId, traceId, w.id)))
        return false;
      return true;
    });

    if (!needsRun.length) {
      // Nothing to trigger — check if there are pending results in DB to poll,
      // excluding widgets whose rerun POST has not returned yet.
      const hasPending = widgets.some((w) => {
        if (!w.dynamicAnalysis) return false;
        if (store.getAnalysis(savedViewId, traceId, w.id)) return false;
        return !analysisInFlightRef.current.has(
          analysisKey(savedViewId, traceId, w.id),
        );
      });
      if (hasPending && !pollIntervalRef.current) {
        startPolling(
          traceId,
          savedViewId,
          pollIntervalRef,
          scopeRef,
          mountedRef,
        );
      }
      return;
    }

    // Mark as triggered
    needsRun.forEach((w) =>
      triggeredRef.current.add(analysisKey(savedViewId, traceId, w.id)),
    );
    needsRun.forEach((w) =>
      analysisInFlightRef.current.add(
        analysisKey(savedViewId, traceId, w.id),
      ),
    );

    // Trigger analysis via API
    const callScope = `${savedViewId}::${traceId}`;
    void triggerAnalysis(
      needsRun,
      traceId,
      savedViewId,
      projectId,
      { isActive: () => mountedRef.current && scopeRef.current === callScope },
    ).then(
      (shouldPoll) => {
        needsRun.forEach((w) =>
          analysisInFlightRef.current.delete(
            analysisKey(savedViewId, traceId, w.id),
          ),
        );
        if (
          shouldPoll &&
          mountedRef.current &&
          scopeRef.current === callScope
        ) {
          startPolling(
            traceId,
            savedViewId,
            pollIntervalRef,
            scopeRef,
            mountedRef,
          );
        }
      },
    );

    return () => {
      if (pollIntervalRef.current) {
        clearInterval(pollIntervalRef.current);
        pollIntervalRef.current = null;
      }
    };
  }, [widgets, traceData, traceId, savedViewId, projectId]);

  // Cleanup on unmount
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (pollIntervalRef.current) {
        clearInterval(pollIntervalRef.current);
        pollIntervalRef.current = null;
      }
    };
  }, []);

  /**
   * Trigger re-analysis for a single widget (Rerun button), under the canvas's
   * own saved view. Shares triggeredRef with the automatic trigger so clearing
   * the cache never fires a duplicate non-rerun POST or premature poll.
   */
  return useCallback(
    async (widget) => {
      if (!widget?.dynamicAnalysis?.prompt || !traceId || !savedViewId) {
        return false;
      }

      const key = analysisKey(savedViewId, traceId, widget.id);
      const callScope = `${savedViewId}::${traceId}`;
      triggeredRef.current.add(key);
      analysisInFlightRef.current.add(key);

      // Clear cache so skeleton shows
      useImagineStore
        .getState()
        .setAnalysis(savedViewId, traceId, widget.id, null);

      let shouldPoll = false;
      try {
        shouldPoll = await triggerAnalysis(
          [widget],
          traceId,
          savedViewId,
          projectId,
          {
            rerun: true,
            isActive: () => mountedRef.current && scopeRef.current === callScope,
          },
        );
      } finally {
        analysisInFlightRef.current.delete(key);
        if (
          shouldPoll &&
          mountedRef.current &&
          scopeRef.current === callScope
        ) {
          startPolling(
            traceId,
            savedViewId,
            pollIntervalRef,
            scopeRef,
            mountedRef,
          );
        }
      }

      return true;
    },
    [traceId, projectId, savedViewId],
  );
}

async function triggerAnalysis(
  widgets,
  traceId,
  savedViewId,
  projectId,
  { rerun = false, isActive = () => true } = {},
) {
  let analyses = [];
  try {
    const response = await axios.post(endpoints.imagineAnalysis.trigger, {
      saved_view_id: savedViewId,
      trace_id: traceId,
      project_id: projectId,
      widgets: widgets.map((w) => ({
        widget_id: w.id,
        prompt: w.dynamicAnalysis.prompt,
      })),
      ...(rerun ? { rerun: true } : {}),
    });

    if (!isActive()) return false;

    // Store completed (cached) or immediately failed items from the POST response
    analyses = response.data?.result?.analyses || [];
    const store = useImagineStore.getState();
    analyses.forEach((a) => {
      const widgetId = a.widgetId || a.widget_id;
      if (a.status === "completed" && a.content) {
        store.setAnalysis(savedViewId, traceId, widgetId, a.content);
      } else if (a.status === "failed") {
        store.setAnalysis(savedViewId, traceId, widgetId, failedAnalysisText(a));
      }
    });
  } catch (err) {
    if (!isActive()) return false;

    let fallbackAnalyses = [];
    try {
      const fallbackResponse = await axios.get(endpoints.imagineAnalysis.poll, {
        params: { saved_view_id: savedViewId, trace_id: traceId },
      });
      fallbackAnalyses = fallbackResponse.data?.result?.analyses || [];
    } catch {
      fallbackAnalyses = [];
    }

    if (!isActive()) return false;

    const store = useImagineStore.getState();
    const rowsByWidget = new Map(
      fallbackAnalyses.map((analysis) => [
        analysis.widgetId || analysis.widget_id,
        analysis,
      ]),
    );
    let hasPending = false;
    fallbackAnalyses.forEach((analysis) => {
      const widgetId = analysis.widgetId || analysis.widget_id;
      if (analysis.status === "completed" && analysis.content) {
        store.setAnalysis(savedViewId, traceId, widgetId, analysis.content);
      } else if (analysis.status === "failed") {
        store.setAnalysis(
          savedViewId,
          traceId,
          widgetId,
          failedAnalysisText(analysis),
        );
      } else {
        hasPending = true;
      }
    });

    const failureText = triggerFailureText(err);
    widgets.forEach((widget) => {
      const analysis = rowsByWidget.get(widget.id);
      const hasUsableRow =
        analysis &&
        (analysis.status === "failed" ||
          analysis.status !== "completed" ||
          Boolean(analysis.content));
      if (!hasUsableRow) {
        store.setAnalysis(savedViewId, traceId, widget.id, failureText);
      }
    });
    return hasPending;
  }

  return (
    analyses.length === 0 ||
    analyses.some((analysis) =>
      analysis.status !== "completed" && analysis.status !== "failed",
    )
  );
}

function startPolling(
  traceId,
  savedViewId,
  intervalRef,
  scopeRef,
  mountedRef,
) {
  if (intervalRef.current) return;

  let failures = 0;
  const scope = `${savedViewId}::${traceId}`;
  const intervalId = setInterval(async () => {
    if (
      !mountedRef.current ||
      intervalRef.current !== intervalId ||
      scopeRef.current !== scope
    ) {
      return;
    }

    try {
      const response = await axios.get(endpoints.imagineAnalysis.poll, {
        params: { saved_view_id: savedViewId, trace_id: traceId },
      });

      if (
        !mountedRef.current ||
        intervalRef.current !== intervalId ||
        scopeRef.current !== scope
      ) {
        return;
      }

      const analyses = response.data?.result?.analyses || [];
      const store = useImagineStore.getState();

      let allDone = true;
      analyses.forEach((a) => {
        const widgetId = a.widgetId || a.widget_id;
        if (a.status === "completed" && a.content) {
          store.setAnalysis(savedViewId, traceId, widgetId, a.content);
        } else if (a.status === "failed") {
          store.setAnalysis(
            savedViewId,
            traceId,
            widgetId,
            failedAnalysisText(a),
          );
        } else {
          allDone = false;
        }
      });

      if (allDone && analyses.length > 0) {
        clearInterval(intervalId);
        if (intervalRef.current === intervalId) {
          intervalRef.current = null;
        }
      }

      failures = 0;
    } catch {
      if (
        !mountedRef.current ||
        intervalRef.current !== intervalId ||
        scopeRef.current !== scope
      ) {
        return;
      }
      failures++;
      if (failures > 10) {
        clearInterval(intervalId);
        if (intervalRef.current === intervalId) {
          intervalRef.current = null;
        }
      }
    }
  }, 3000);

  intervalRef.current = intervalId;
}
