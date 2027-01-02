import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useParams } from "react-router";
import { Link as RouterLink, useSearchParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Skeleton,
  Stack,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { retireHubFirstVisitStrip } from "src/sections/insights-hub/hubStripMemory";
import { paths } from "src/routes/paths";
import InsightsReplayScope from "src/components/insights-replay-scope";
import { INSIGHTS_REPLAY_BLOCK_PROPS } from "src/utils/insights-telemetry";
import {
  INSIGHTS_NEW_PARAM,
  INSIGHTS_SEED_PARAM,
  readHandoff,
} from "src/sections/projects/observeHandoff";
import { OBSERVE_TABS } from "../common";
import {
  insightsErrorMessage,
  projectMissing,
  useInsightsConfigs,
} from "./insightsApi";
import { useOneColumn } from "./insightsHooks";
import { ErrorState } from "./parts";
import InsightsEmpty from "./InsightsEmpty";
import NewReport from "./NewReport";
import ReportPage from "./ReportPage";
import ReportRail from "./ReportRail";
import RerunDialog from "./RerunDialog";
import { seedBanner } from "./reportSeedBanner";

// The Insights tab: reports on the left, the open one on the right. The URL is
// the source of truth:
//   (none)                       the latest report (or the welcome page)
//   ?new=1[&seed=<key>][&lens=]  new report; seed is a hand-off from a view
//   ?report=<id>[&run=<id>]      a report, its latest run or the given one
//     [&category=<id>]           the category explorer instead of the report
//     [&example=<unit id>]       the example panel open over either
//   ?state=empty                 in the hub: no reports yet (a preview)
const LENS_PARAM = "lens";
const PREVIEW_PARAM = "state";
// The rail's list in the empty preview: no reports, nothing loading.
const NO_REPORTS = Object.freeze({
  data: [],
  isLoading: false,
  isError: false,
  refetch: () => {},
});
// Each preview's list: no reports, one still loading, one that failed.
const PREVIEW_REPORTS = Object.freeze({
  empty: NO_REPORTS,
  loading: Object.freeze({
    data: undefined,
    isLoading: true,
    isError: false,
    refetch: () => {},
  }),
  error: Object.freeze({
    data: undefined,
    isLoading: false,
    isError: true,
    error: null,
    refetch: () => {},
  }),
});
const REPORT_PARAM = "report";
const RUN_PARAM = "run";
const CATEGORY_PARAM = "category";
const EXAMPLE_PARAM = "example";
const OBSERVE_TAB_PARAM = "tab";
const RAIL_KEY = "insights-rail-collapsed";
// Below this width the rail and the report's table don't fit side by side.
const RAIL_FITS_WIDTH = 1440;

// The saved choice, or null when the viewer hasn't made one.
const readRailCollapsed = (key) => {
  try {
    const saved = globalThis.localStorage?.getItem(key);
    return saved == null ? null : saved === "1";
  } catch {
    return null;
  }
};

export default function InsightsView() {
  const { observeId } = useParams();
  const { inHub } = useInsightsHub();
  const railKey = inHub ? `hub-${RAIL_KEY}` : RAIL_KEY;
  const [searchParams, setSearchParams] = useSearchParams();
  const isNew = searchParams.get(INSIGHTS_NEW_PARAM) === "1";
  const seedKey = searchParams.get(INSIGHTS_SEED_PARAM);
  const lens = searchParams.get(LENS_PARAM);
  const reportId = searchParams.get(REPORT_PARAM);
  const runId = searchParams.get(RUN_PARAM);
  const categoryId = searchParams.get(CATEGORY_PARAM);
  const exampleId = searchParams.get(EXAMPLE_PARAM);
  const seed = useMemo(() => readHandoff(seedKey), [seedKey]);
  // In the hub, ?state=empty previews a project with no reports yet, and
  // ?state=loading or ?state=error Reports' own skeleton and error panel.
  const previewed = inHub
    ? PREVIEW_REPORTS[searchParams.get(PREVIEW_PARAM)]
    : null;
  const fetchedConfigs = useInsightsConfigs(observeId);
  const configs = previewed || fetchedConfigs;
  const [rerunConfig, setRerunConfig] = useState(null);
  // Read on the first render, so a wide screen never flashes a closed rail.
  const railFits = useMediaQuery(
    `(min-width:${inHub ? 1200 : RAIL_FITS_WIDTH}px)`,
    {
      noSsr: true,
    },
  );
  const [savedCollapsed, setCollapsed] = useState(() =>
    readRailCollapsed(railKey),
  );
  // A phone shows the list or the report, never both: the list opens over the
  // report's place and closes with a choice from it, whatever was saved.
  const oneColumn = useOneColumn();
  const [listOpen, setListOpen] = useState(false);
  const collapsed = oneColumn ? !listOpen : savedCollapsed ?? !railFits;
  const listOnly = oneColumn && listOpen && !(reportId && categoryId);

  // Each move replaces the report's params but keeps the Observe page's
  // `tab=insights`; without it the tab bar falls back to Traces.
  const go = useCallback(
    (params, options) =>
      setSearchParams(
        inHub
          ? params
          : { ...params, [OBSERVE_TAB_PARAM]: OBSERVE_TABS.INSIGHTS },
        options,
      ),
    [inHub, setSearchParams],
  );

  // With nothing chosen, open the most recent report.
  const firstId = configs.data?.[0]?.id;
  useEffect(() => {
    if (isNew || reportId || !firstId) return;
    go({ [REPORT_PARAM]: firstId }, { replace: true });
  }, [isNew, reportId, firstId, go]);

  const toggleRail = () => {
    if (oneColumn) {
      setListOpen(!listOpen);
      return;
    }
    const next = !collapsed;
    try {
      globalThis.localStorage?.setItem(railKey, next ? "1" : "0");
    } catch {
      // The choice lasts until the page reloads.
    }
    setCollapsed(next);
  };

  const openReport = useCallback((id) => go({ [REPORT_PARAM]: id }), [go]);
  const showRun = useCallback(
    (configId, nextRunId, options) =>
      go({ [REPORT_PARAM]: configId, [RUN_PARAM]: nextRunId }, options),
    [go],
  );
  // The viewer's own move that replaces the URL on the same pathname (a
  // report started or deleted): the hub's first-visit strip retires, as on
  // any navigation.
  const replaceAfterAction = useCallback(
    (params) => {
      retireHubFirstVisitStrip();
      go(params, { replace: true });
    },
    [go],
  );
  const newReport = useCallback(
    (nextLens) =>
      go({
        [INSIGHTS_NEW_PARAM]: "1",
        ...(nextLens ? { [LENS_PARAM]: nextLens } : {}),
      }),
    [go],
  );
  // The explorer is a place (Back returns to the report); the example panel
  // is a layer over it, so opening one replaces the entry.
  const setView = useCallback(
    (patch, { push = false } = {}) =>
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          Object.entries(patch).forEach(([key, value]) => {
            const param = key === "category" ? CATEGORY_PARAM : EXAMPLE_PARAM;
            if (value) next.set(param, value);
            else next.delete(param);
          });
          return next;
        },
        { replace: !push },
      ),
    [setSearchParams],
  );

  // A deleted project's reports went with it: one message for the page, not
  // "not found" from the list and the report each, with retries that can't
  // help.
  const projectGone = configs.isError && projectMissing(configs.error);

  let content;
  if (projectGone) {
    content = (
      <Box sx={{ px: 3, pt: 2.5, maxWidth: 1180, mx: "auto" }}>
        <Alert
          severity="error"
          action={
            <Button
              component={RouterLink}
              to={paths.dashboard.observe}
              variant="outlined"
              color="inherit"
              size="small"
            >
              Open projects
            </Button>
          }
        >
          This project can&apos;t be found. It may have been deleted, and its
          reports with it.
        </Alert>
      </Box>
    );
  } else if (isNew) {
    // Where a hand-off in the hub came from, with its way back. It is the
    // one banner: New report then leaves out its own source line.
    const cameFrom = inHub ? seedBanner(seed, observeId) : null;
    content = (
      <Box sx={{ px: 3, pt: 2.5 }}>
        {cameFrom && (
          <Alert
            severity="info"
            icon={<Iconify icon="solar:link-linear" width={14} />}
            action={
              cameFrom.href ? (
                <Button
                  size="small"
                  color="inherit"
                  component={RouterLink}
                  to={cameFrom.href}
                >
                  {cameFrom.label}
                </Button>
              ) : undefined
            }
            sx={{ mb: 2 }}
          >
            {cameFrom.text}
          </Alert>
        )}
        {seedKey && !seed && (
          <Alert severity="info" sx={{ mb: 2 }}>
            The rows handed over from the other view are no longer available in
            this tab, so this report starts from a time window instead.
          </Alert>
        )}
        <NewReport
          key={seedKey || lens || "new"}
          projectId={observeId}
          seed={seed}
          sourceShown={Boolean(cameFrom)}
          initialLens={lens}
          configs={configs.data}
          onCancel={() => go(reportId ? { [REPORT_PARAM]: reportId } : {})}
          // Replace the new-report entry so Back from the report skips it.
          onStarted={(configId, nextRunId) =>
            replaceAfterAction({
              [REPORT_PARAM]: configId,
              [RUN_PARAM]: nextRunId,
            })
          }
        />
      </Box>
    );
  } else if (reportId) {
    content = (
      <ReportPage
        key={reportId}
        projectId={observeId}
        configId={reportId}
        runId={runId}
        categoryId={categoryId}
        exampleId={exampleId}
        onSelectRun={(nextRunId) => showRun(reportId, nextRunId)}
        onView={setView}
        onDeleted={() => replaceAfterAction({})}
        onStarted={(configId, nextRunId) => showRun(configId, nextRunId)}
        projectPending={configs.isLoading}
      />
    );
  } else if (!configs.isLoading && !configs.isError && !firstId) {
    content = <InsightsEmpty onNew={newReport} />;
  } else if (configs.isLoading) {
    content = (
      <Stack spacing={2} sx={{ px: 3, pt: 2.5, maxWidth: 1180, mx: "auto" }}>
        <Skeleton variant="text" width={320} height={32} />
        <Skeleton variant="rounded" height={248} />
        <Skeleton variant="text" width="55%" height={36} />
        <Skeleton variant="rounded" height={160} />
      </Stack>
    );
  } else if (configs.isError) {
    // The rail starts collapsed below 1440px, so the error and its Retry
    // are shown here too, not only in the rail.
    content = (
      <Box sx={{ px: 3, pt: 2.5, maxWidth: 1180, mx: "auto" }}>
        <ErrorState
          message={insightsErrorMessage(
            configs.error,
            "Reports could not be loaded.",
          )}
          onRetry={() => configs.refetch()}
        />
      </Box>
    );
  } else {
    content = null;
  }

  // Session Replay records the page as an empty box, portals included.
  return (
    <InsightsReplayScope>
      <Box
        {...INSIGHTS_REPLAY_BLOCK_PROPS}
        sx={{ display: "flex", height: "100%", minHeight: 0 }}
      >
        <ReportRail
          key={observeId}
          configsQuery={configs}
          selectedId={isNew ? null : reportId}
          // The category explorer has its own tree, so it gets the width.
          collapsed={collapsed || Boolean(reportId && categoryId)}
          onToggle={() => {
            if (reportId && categoryId) {
              // Showing the reports leaves the explorer for its report.
              setView({ category: null }, { push: true });
              if (collapsed) toggleRail();
            } else toggleRail();
          }}
          onNew={(nextLens) => {
            setListOpen(false);
            newReport(nextLens);
          }}
          onOpen={(id) => {
            setListOpen(false);
            openReport(id);
          }}
          onRerun={setRerunConfig}
          onDeleted={(id) => {
            if (id === reportId) replaceAfterAction({});
          }}
        />
        <Box
          component="main"
          id="insights-pane"
          sx={{
            flex: 1,
            minWidth: 0,
            overflowY: "auto",
            position: "relative",
            bgcolor: "background.paper",
            // Kept mounted, so a question being answered goes on.
            display: listOnly ? "none" : undefined,
          }}
        >
          {content}
        </Box>
        <RerunDialog
          open={Boolean(rerunConfig)}
          projectId={observeId}
          config={rerunConfig}
          onClose={() => setRerunConfig(null)}
          onStarted={(configId, nextRunId) => {
            setRerunConfig(null);
            setListOpen(false);
            showRun(configId, nextRunId);
          }}
        />
      </Box>
    </InsightsReplayScope>
  );
}
