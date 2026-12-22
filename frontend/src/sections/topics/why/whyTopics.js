import { useEffect, useRef, useState } from "react";
import { useQueries } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "src/components/snackbar";
import { paths } from "src/routes/paths";
import {
  actionErrorMessage,
  errorStatus,
} from "src/sections/projects/requestErrors";
import { useTopicsConfig } from "src/sections/topics/explore/api/configApi";
import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";
import {
  readLiveTopics,
  useLiveRead,
} from "src/sections/topics/explore/live/liveApi";
import { topicLens } from "src/sections/topics/explore/topicsFromInsights";
import { MEASURE_REFUSALS } from "./MeasureMenu";
import { forwardedState, startExplanation } from "./whyApi";

// The reads and the start behind a topic's toolbar on the Why page (Measure
// and Scope) and the topic picks in "Explain a number": a lens's measures
// and topics, read from Topics only while a menu is open, the lens's name,
// and one start at a time that opens the new explanation.

const isText = (value) => typeof value === "string" && value.trim() !== "";
const listOf = (value) => (Array.isArray(value) ? value : []);

/** Why Compare is off for a topic: its filters, or a report's own days. */
export const COMPARE_NEEDS_NO_FILTERS =
  "Release comparisons work without filters";
export const COMPARE_REPORT_DAYS = "A report sample keeps its own days";

/**
 * What a topic's explanation counts, for its Scope tooltip: "Live topic",
 * "Live topic · 2 active filters", or "Topic · report sample".
 */
export function topicScopeText(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (isText(metric?.run_id)) return "Topic · report sample";
  const count = Number(explanation?.request?.scope?.filter_count) || 0;
  // All topics: a lens and no topic.
  const what =
    metric?.type === "topic_measure" && !isText(metric?.topic_id)
      ? "Every topic's sessions"
      : "Live topic";
  if (count > 0) {
    return `${what} · ${count} active filter${count === 1 ? "" : "s"}`;
  }
  return what;
}

/**
 * Why a topic's explanation cannot be compared around a release, or "":
 * the server compares a filtered topic only as it was found, and a report
 * sample only over its report's days.
 */
export function topicCompareBlock(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (isText(metric?.run_id)) return COMPARE_REPORT_DAYS;
  if (Number(explanation?.request?.scope?.filter_count) > 0) {
    return COMPARE_NEEDS_NO_FILTERS;
  }
  return "";
}

// The settings read's refusals that hold for the lens reads too: no
// licence (402, 403), or Topics off for the organization (404).
const TOPICS_REFUSED = new Set([402, 403, 404]);

/**
 * Whether Topics answers the project's reads, so a topic's Measure and
 * Scope can list its lens's measures and topics. Its settings are behind
 * the same switch and licence as those reads, so once the settings read is
 * refused they would be too. A report sample's explanation is shown under
 * a switch of its own, and stays open while Topics is off. True while the
 * settings are still read, after a failure that is not a refusal (a later
 * read may answer), and with no project.
 */
export function useTopicReadsOn(projectId) {
  const config = useTopicsConfig(projectId);
  return !(config.isError && TOPICS_REFUSED.has(errorStatus(config.error)));
}

/** A lens's measure catalog from Topics, read while `enabled`. */
export function useTopicMeasureCatalog(
  projectId,
  lens,
  { enabled = true } = {},
) {
  return useLiveRead(
    "measures",
    { project_id: projectId, lens },
    enabled && isText(lens),
  );
}

/**
 * The topics of an explanation's lens, read while `enabled`: a live
 * topic's lens over the explanation's window and measure, or a report
 * sample's topics from its saved run. `explanation` may be just
 * `{ request: { metric: { lens }, window } }`.
 */
export function useLensTopics(projectId, explanation, { enabled = true } = {}) {
  const metric = explanation?.request?.metric ?? {};
  const window = explanation?.request?.window ?? {};
  const params = { project_id: projectId, lens: metric.lens };
  if (isText(metric.run_id)) {
    params.source = "insights_report";
    params.run_id = metric.run_id;
  } else {
    if (isText(window.start)) params.start = window.start;
    if (isText(window.end)) params.end = window.end;
    if (isText(metric.id)) params.measure = metric.id;
  }
  return useLiveRead("overview", params, enabled && isText(metric.lens));
}

// Refusals a second read does not change.
const NOT_RETRIED = new Set([400, 401, 402, 403, 404, 409, 422, 429]);

/**
 * The live topics of several lenses at once, for the Scope list of
 * "Explain a number": one read per lens over `window` (`{ start, end }`),
 * each kept under the same key as the overview's own read of it. The
 * reads, in the order of `lensIds`.
 */
export function useLensesTopics(
  projectId,
  lensIds,
  window,
  { enabled = true } = {},
) {
  return useQueries({
    queries: listOf(lensIds).map((lens) => {
      const params = {
        project_id: projectId,
        lens,
        start: window?.start,
        end: window?.end,
      };
      return {
        queryKey: [...topicsKeys.all, projectId, "overview", params],
        queryFn: ({ signal }) => readLiveTopics("overview", params, signal),
        enabled: enabled && Boolean(projectId),
        staleTime: 15_000,
        retry: (count, error) =>
          count < 1 && !NOT_RETRIED.has(errorStatus(error)),
        meta: { errorHandled: true },
      };
    }),
  });
}

/** The topics of an overview read, `[{ id, name, sessions }]`. */
export function lensTopics(overview) {
  return listOf(overview?.topics)
    .filter((row) => isText(row?.id) && isText(row.name))
    .map((row) => ({
      id: row.id,
      name: row.name,
      sessions: Number.isFinite(row.sessions) ? row.sessions : null,
    }));
}

/**
 * A lens's name: the project's own from its Topics settings, else the
 * built-in lens's ("What users want") for a report-backed topic. `pending`
 * while the settings are still read and nothing names it yet.
 */
export function useLensName(projectId, lens) {
  const config = useTopicsConfig(
    projectId && isText(lens) ? projectId : undefined,
  );
  const own = listOf(config.data?.lenses).find((item) => item?.id === lens);
  if (isText(own?.name)) return { name: own.name, pending: false };
  if (config.isLoading) return { name: "", pending: true };
  const builtin = isText(lens) ? topicLens(lens)?.name : null;
  return { name: isText(builtin) ? builtin : "", pending: false };
}

/**
 * Starts an explanation and opens it, one start at a time across the
 * controls that share `busy`: `{ start(body, subject), refusal }`. The
 * page it opens keeps where this page was opened from, and names `subject`
 * while it loads. A licence or rate refusal is said next to the control
 * (`refusal`); any other failure in a toast. A start that answers after
 * the user moved on neither opens nor reports anything.
 */
export function useStartAndOpen({ projectId, busy, setBusy }) {
  const navigate = useNavigate();
  const location = useLocation();
  const [refusal, setRefusal] = useState("");
  // False once the user has moved on from this explanation.
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const start = async (body, subject = null) => {
    if (busy) return;
    setRefusal("");
    setBusy(true);
    const stillHere = () => mountedRef.current;
    try {
      const started = await startExplanation(
        body,
        // A licence refusal is said here, so the app adds no toast for it.
        { upgradeRefusalHandled: true },
      );
      if (started?.id && stillHere()) {
        navigate(paths.dashboard.insightsHub.why(projectId, started.id), {
          state: forwardedState(location.state, subject),
        });
      }
    } catch (err) {
      if (!stillHere()) return;
      const said = MEASURE_REFUSALS[errorStatus(err)];
      if (said) {
        setRefusal(said);
      } else {
        enqueueSnackbar(
          actionErrorMessage(err, {
            fallback: "Couldn't explain this number.",
          }),
          { variant: "error" },
        );
      }
    } finally {
      setBusy(false);
    }
  };

  return { start, refusal };
}
