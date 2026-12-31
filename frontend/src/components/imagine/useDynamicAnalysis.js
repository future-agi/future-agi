import { useCallback, useEffect, useRef } from "react";
import axios, { endpoints } from "src/utils/axios";
import { RESPONSE_CODES } from "src/utils/constants";
import {
  getRefusalMessage,
  getUpgradeRequiredMessage,
} from "src/utils/errorUtils";
import { isShowableText } from "src/utils/safeMessage";
import useImagineStore, { analysisKey } from "./useImagineStore";

const failedAnalysisText = (analysis) =>
  `*Analysis failed: ${analysis.error || "Unknown error"}. Click Rerun to retry.*`;

// A usage refusal can name a budget, its limit and who can raise it.
const REFUSAL_MAX_LENGTH = 500;

const isPaymentRequired = (err) =>
  (err?.statusCode ?? err?.response?.status) ===
  RESPONSE_CODES.PAYMENT_REQUIRED;

// What a widget shows when its analysis was not started. A 402 says why (no
// credits, a pause, the plan) in the server's words.
const notStartedText = (err) => {
  if (!isPaymentRequired(err)) {
    return "*Analysis could not be started. Click Rerun to retry.*";
  }
  const data = err?.response?.data || err;
  const reason =
    getRefusalMessage(err) ||
    getUpgradeRequiredMessage(err) ||
    [data.message, data.upgrade_cta?.text]
      .filter((text) => isShowableText(text, { maxLength: REFUSAL_MAX_LENGTH }))
      .map((text) => (/[.!?]$/.test(text) ? text : `${text}.`))
      .join(" ") ||
    "Your organization needs credits or a plan that includes AI analysis.";
  return `**Analysis not run.** ${reason}`;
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
  const rerunInFlightRef = useRef(new Set());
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
    rerunInFlightRef.current.clear();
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
        return !rerunInFlightRef.current.has(
          analysisKey(savedViewId, traceId, w.id),
        );
      });
      if (hasPending && !pollIntervalRef.current) {
        startPolling(traceId, savedViewId, pollIntervalRef);
      }
      return;
    }

    // Mark as triggered
    needsRun.forEach((w) =>
      triggeredRef.current.add(analysisKey(savedViewId, traceId, w.id)),
    );

    // Trigger analysis via API
    triggerAnalysis(needsRun, traceId, savedViewId, projectId);

    // Start polling for results
    startPolling(traceId, savedViewId, pollIntervalRef);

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
      rerunInFlightRef.current.add(key);

      // Clear cache so skeleton shows
      useImagineStore
        .getState()
        .setAnalysis(savedViewId, traceId, widget.id, null);

      let refused = false;
      try {
        refused = await triggerAnalysis(
          [widget],
          traceId,
          savedViewId,
          projectId,
          { rerun: true },
        );
      } finally {
        rerunInFlightRef.current.delete(key);
        // After a refusal there is nothing new to wait for, and the earlier
        // answer still in the DB would replace the reason.
        if (!refused && mountedRef.current && scopeRef.current === callScope) {
          startPolling(traceId, savedViewId, pollIntervalRef);
        }
      }

      return true;
    },
    [traceId, projectId, savedViewId],
  );
}

// Start analysis for these widgets. Resolves to true when the server refused
// it with a 402.
async function triggerAnalysis(
  widgets,
  traceId,
  savedViewId,
  projectId,
  { rerun = false } = {},
) {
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

    // Store completed (cached) or immediately failed items from the POST response
    const analyses = response.data?.result?.analyses || [];
    const store = useImagineStore.getState();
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
      }
    });
    return false;
  } catch (err) {
    // eslint-disable-next-line no-console
    console.error("Failed to trigger analysis:", err);
    // The whole request is refused, also for widgets that already have an
    // answer in the DB: those keep it. A rerun asked for a new one.
    const saved = rerun ? [] : await fetchAnalyses(traceId, savedViewId);
    const store = useImagineStore.getState();
    widgets.forEach((w) => {
      const analysis = saved.find((a) => (a.widgetId || a.widget_id) === w.id);
      if (analysis?.status === "completed" && analysis.content) {
        store.setAnalysis(savedViewId, traceId, w.id, analysis.content);
      } else if (!analysis || analysis.status === "failed") {
        store.setAnalysis(savedViewId, traceId, w.id, notStartedText(err));
      }
      // Otherwise it is running already, and polling brings its result.
    });
    return isPaymentRequired(err);
  }
}

async function fetchAnalyses(traceId, savedViewId) {
  try {
    const response = await axios.get(endpoints.imagineAnalysis.poll, {
      params: { saved_view_id: savedViewId, trace_id: traceId },
    });
    return response.data?.result?.analyses || [];
  } catch {
    return [];
  }
}

function startPolling(traceId, savedViewId, intervalRef) {
  if (intervalRef.current) return;

  let failures = 0;

  intervalRef.current = setInterval(async () => {
    try {
      const response = await axios.get(endpoints.imagineAnalysis.poll, {
        params: { saved_view_id: savedViewId, trace_id: traceId },
      });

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

      if (allDone || analyses.length === 0) {
        clearInterval(intervalRef.current);
        intervalRef.current = null;
      }

      failures = 0;
    } catch {
      failures++;
      if (failures > 10) {
        clearInterval(intervalRef.current);
        intervalRef.current = null;
      }
    }
  }, 3000);
}
