import { useContext, useEffect } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { INSIGHTS_NEW_PARAM } from "src/sections/projects/observeHandoff";
import {
  fetchConfig,
  fetchConfigs,
  fetchRun,
  insightsKeys,
} from "./insightsApi";

// The hub's Reports tab read its list of reports, the open report and its
// run only once the hub had checked the project and the tab's code had
// loaded, so its first finding showed seconds after the page opened. The
// hub starts those reads as soon as it knows the tab is open, beside its
// own checks: the tab's code, the list and, from the URL or the list, the
// report and its run. They are the reads the page makes (the same keys and
// requests), so the page finds them in the cache or joins them on the way.

// The tab's code, as the hub's route loads it.
const loadView = () => import("./InsightsView");

// Started before the page that says why a plan has no Insights: that page
// says it, not a toast from here. A read that fails stays failed in the
// cache, and the page reads it again and says what went wrong itself.
const QUIET = { upgradeRefusalHandled: true };

function ensure(queryClient, queryKey, read) {
  return queryClient
    .ensureQueryData({
      queryKey,
      queryFn: ({ signal }) => read(signal),
      retry: false,
      meta: { errorHandled: true },
    })
    .catch(() => null);
}

/**
 * Starts the Reports tab's reads for one project: the list of reports and,
 * unless a new report is open, the report the tab opens (`reportId`, else
 * the newest) and its run (`runId`, else that report's latest). Resolves
 * with the report it read ahead, or null. Never rejects.
 */
export function prefetchReports(
  queryClient,
  projectId,
  { reportId = null, runId = null, isNew = false, loadCode = true } = {},
) {
  if (!queryClient || !projectId) return Promise.resolve(null);
  if (loadCode) loadView().catch(() => {});
  const readList = (signal) => fetchConfigs(projectId, signal, QUIET);
  const list = ensure(queryClient, insightsKeys.configs(projectId), readList);
  if (isNew) return list.then(() => null);
  const readConfig = (id) =>
    ensure(queryClient, insightsKeys.config(id), (signal) =>
      fetchConfig(id, signal, QUIET),
    );
  const readRun = (id) =>
    ensure(queryClient, insightsKeys.run(id), (signal) =>
      fetchRun(id, signal, QUIET),
    );
  // What the URL names starts at once, beside the list.
  if (reportId) readConfig(reportId);
  if (runId) readRun(runId);
  return list.then((configs) => {
    const all = Array.isArray(configs) ? configs : [];
    const listed = reportId
      ? all.find((item) => item?.id === reportId)
      : all[0];
    if (!listed?.id) return null;
    // The newest report, which the tab opens with none named.
    if (!reportId) readConfig(listed.id);
    // Its latest run, as the list names it: no wait for the report itself.
    const latest = listed.latest_run?.id;
    if (!runId && latest) readRun(latest);
    return listed;
  });
}

/**
 * The hub page's call: while the Reports tab itself is open (`open`), its
 * reads start from the URL's report, run and new-report params. A preview
 * of the tab's states reads nothing.
 */
export function useEarlyReportsRead(projectId, open, searchParams) {
  // The app's cache, when there is one (a page rendered on its own may have
  // none).
  const queryClient = useContext(QueryClientContext);
  const reportId = open ? searchParams?.get("report") || null : null;
  const runId = open ? searchParams?.get("run") || null : null;
  const isNew = open && searchParams?.get(INSIGHTS_NEW_PARAM) === "1";
  useEffect(() => {
    if (!open) return;
    prefetchReports(queryClient, projectId, { reportId, runId, isNew });
  }, [queryClient, projectId, open, reportId, runId, isNew]);
}
