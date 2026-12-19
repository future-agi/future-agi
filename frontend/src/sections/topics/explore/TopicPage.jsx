import React, {
  lazy,
  Suspense,
  useCallback,
  useContext,
  useEffect,
  useMemo,
} from "react";
import PropTypes from "prop-types";
import { QueryClientContext } from "@tanstack/react-query";
import {
  Link as RouterLink,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Breadcrumbs,
  Button,
  Link,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useGetProjectDetails } from "src/api/project/project-detail";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import { LoadingScreen } from "src/components/loading-screen";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import CategoryExplorer from "src/sections/projects/Insights/CategoryExplorer";
import ExamplePanel from "src/sections/projects/Insights/ExamplePanel";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import {
  ReportProvider,
  useReportModel,
} from "src/sections/projects/Insights/reportContext";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { useTopicsExploreEnabled } from "../topicsExploreFlag";
import { useTopicsLiveEnabled } from "../topicsLiveFlag";
import TopicWhyButton from "../why/TopicWhyButton";
import { isTopicsActive, useTopicsConfig } from "./api/configApi";
import { prefetchTopicDetail } from "./api/topicApi";
import TopicDetailSummary from "./TopicDetailSummary";
import TopicBreakdown from "./TopicBreakdown";
import { useTopicsCloseLoopEnabled } from "./closeLoopFlag";
import CloseLoop, { CLOSE_LOOP_ID } from "./topic/CloseLoop";
import { NoSampleLabel, SampleLabel } from "./TopicsOverview";
import { useTopicHandoffs } from "./topicHandoffs";
import { useTopicsOverview } from "./topicsApi";
import {
  categoryResolution,
  sampleOf,
  sampleText,
  topicLens,
} from "./topicsFromInsights";

// /dashboard/insights/:observeId/topics/:lens/:topicId[?example=<unit>]: one
// topic of a lens's report, read through the report's category view. Its two
// hand-offs stay in the hub. ?state=loading|error|empty previews those states
// (the hub frame leaves a topic page's previews to it). Every state keeps the
// breadcrumb and sample label: while the run's own read loads or fails, the
// label shows the run the report list names; with no list, a skeleton while
// loading and "sample unavailable" on error, never "no sample yet". Its two
// hand-offs live in topicHandoffs.js, shared with the overview's row menu.

const emptyTitle = (lens, run, projectName) => {
  if (!lens) return "No such lens";
  if (!run) return "No finished report for this lens";
  return `This topic is not in ${projectName}`;
};

/** "30 sessions · 28% of the sample · From report · sample of 108 · …" */
const titleTip = (topic, sample) => {
  const count = topic.stats?.count ?? 0;
  return [
    `${formatCount(count)} ${count === 1 ? "session" : "sessions"}`,
    sample.n ? `${formatPercent(count / sample.n)} of the sample` : null,
    sampleText(sample),
  ]
    .filter(Boolean)
    .join(" · ");
};

/** The sample label when the report list could not be read. */
const UnknownSampleLabel = () => (
  <Typography variant="s1" color="text.secondary" sx={{ whiteSpace: "nowrap" }}>
    From report · sample unavailable
  </Typography>
);

/** Topics / <lens> / <current> on the left; the sample label and actions. */
function TopicHeader({ lensPath, lensName, current, title, children }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      columnGap={2}
      rowGap={1}
      sx={{ px: 2, pt: 1, minWidth: 0 }}
    >
      <Breadcrumbs
        sx={{
          flex: title ? "1 0 100%" : "1 1 240px",
          minWidth: 0,
          typography: "s1",
          // One line: the last crumb is cut with an ellipsis, not wrapped.
          "& .MuiBreadcrumbs-ol": { flexWrap: "nowrap" },
          "& .MuiBreadcrumbs-li": { minWidth: 0 },
          "& .MuiBreadcrumbs-li:not(:last-of-type)": { flexShrink: 0 },
        }}
      >
        <Link component={RouterLink} to={lensPath} color="text.secondary">
          Topics
        </Link>
        {lensName && (
          <Link component={RouterLink} to={lensPath} color="text.secondary">
            {lensName}
          </Link>
        )}
        {current}
      </Breadcrumbs>
      {title && (
        <Typography
          component="h2"
          variant="m2"
          sx={{
            flex: "1 1 210px",
            minWidth: 0,
            fontWeight: 600,
            overflowWrap: "anywhere",
          }}
        >
          {title}
        </Typography>
      )}
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={1}
        sx={{
          minWidth: 0,
          maxWidth: "100%",
          "& > a": { whiteSpace: "normal" },
        }}
      >
        {children}
      </Stack>
    </Stack>
  );
}

TopicHeader.propTypes = {
  lensPath: PropTypes.string.isRequired,
  lensName: PropTypes.string,
  current: PropTypes.node,
  title: PropTypes.string,
  children: PropTypes.node,
};

const loadLiveDetail = () => import("./topic/LiveTopicDetail");
const LiveTopicDetail = lazy(loadLiveDetail);

// A link that names its whole scope (its window and measure, as the Topics
// list's links do, with no saved filters) starts the live page's code and
// its read while the project's Topics settings still load, instead of
// after them.
function useEarlyLiveRead(projectId, topicId, params) {
  const client = useContext(QueryClientContext);
  const start = params.get("start");
  const end = params.get("end");
  const measure = params.get("measure");
  const compare = params.get("compare") || "prev7";
  const scoped = Boolean(start && end && measure) && !params.has("cohort");
  useEffect(() => {
    if (!scoped) return;
    loadLiveDetail().catch(() => {});
    prefetchTopicDetail(client, projectId, topicId, {
      start,
      end,
      measure,
      compare,
    });
  }, [client, projectId, topicId, scoped, start, end, measure, compare]);
}
const TopicFixPlan = lazy(() => import("./topic/TopicFixPlan"));

const topicPending = (
  <Skeleton variant="rounded" height={220} aria-label="Loading topic" />
);

// The project's live Topics settings decide what a plain topic link opens:
// with Topics live (or sorting, or paused) the live topic page, else the
// report's. A failed read (Topics off on this server) keeps the report's.
function TopicPageBySource({ projectId, live, report }) {
  const { topicId } = useParams();
  const [params] = useSearchParams();
  useEarlyLiveRead(projectId, topicId, params);
  const config = useTopicsConfig(projectId);
  if (config.isLoading) return topicPending;
  const active = !config.isError && isTopicsActive(config.data, projectId);
  return active ? live : report;
}

TopicPageBySource.propTypes = {
  projectId: PropTypes.string.isRequired,
  live: PropTypes.node.isRequired,
  report: PropTypes.node.isRequired,
};

// A topic's one address, /dashboard/insights/:observeId/topics/:lens/:id,
// opens the live topic page whenever Topics is live for the project. Only a
// link that asks for the report (source=report, or a run=) opens the
// report's topic page there; source=live always asks for the live one.
export default function TopicPage() {
  const [params] = useSearchParams();
  const { observeId, lens, topicId } = useParams();
  const live = useTopicsLiveEnabled();
  const source = params.get("source");
  const report = <ReportTopicPage key={`${observeId}/${lens}/${topicId}`} />;
  const liveDetail = (
    <Suspense fallback={topicPending}>
      <LiveTopicDetail
        key={`${observeId}/${lens}/${topicId}/${params.get("start")}/${params.get("end")}`}
      />
    </Suspense>
  );
  if (!live) {
    if (source !== "live") return report;
    return (
      <EmptyState
        title="Live Topics is unavailable"
        icon="solar:widget-4-linear"
      />
    );
  }
  if (source === "report" || params.has("run")) return report;
  if (source === "live") return liveDetail;
  return (
    <TopicPageBySource
      projectId={observeId}
      live={liveDetail}
      report={report}
    />
  );
}

function ReportTopicPage() {
  const canWrite = useCanStartRuns();
  const liveEnabled = useTopicsLiveEnabled();
  const { observeId, lens: lensId, topicId } = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const preview = searchParams.get("state");
  const exampleId = searchParams.get("example");
  const lens = topicLens(lensId);
  const requestedRun = searchParams.get("run");
  const query = useTopicsOverview(observeId, lens?.id, requestedRun);
  const run = preview ? null : query.run;
  const config = query.source?.config;
  const model = useReportModel(config, run);
  const handoffs = useTopicHandoffs({ observeId, lens, run });
  // Instant eval is Enterprise: without it, Check every session is marked
  // and lands on its upgrade page.
  const askDenied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  const closeLoop = useTopicsCloseLoopEnabled();
  const explore = useTopicsExploreEnabled();
  // The hub frame has already loaded the project, so this reads its cache
  // and leaves revalidation to the frame.
  const { data: project } = useGetProjectDetails(observeId, false);
  // An unknown lens leads back to the Topics tab, which picks a lens.
  const topicsPath = paths.dashboard.insightsHub.overview(observeId);
  const lensPath = lens
    ? `${topicsPath}?${new URLSearchParams({ lens: lensId, ...(liveEnabled ? { source: "report" } : {}) })}`
    : topicsPath;

  // However the page opens: an overview row, the topic tree, a link.
  useEffect(() => {
    trackEvent(Events.topicsTopicOpened, {
      project_id: observeId,
      lens: lensId,
    });
  }, [observeId, lensId, topicId]);

  const openExample = useCallback(
    (unitId) =>
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          if (unitId) next.set("example", unitId);
          else next.delete("example");
          return next;
        },
        { replace: true },
      ),
    [setSearchParams],
  );
  const openCategory = useCallback(
    (id) => {
      const params = new URLSearchParams(searchParams);
      params.delete("example");
      const next = paths.dashboard.insightsHub.topic(observeId, lensId, id);
      navigate(params.size ? `${next}?${params}` : next);
    },
    [navigate, observeId, lensId, searchParams],
  );
  const context = useMemo(
    () => ({
      ...model,
      projectId: observeId,
      runId: run?.id,
      unit: "sessions",
      openCategory,
      openExample,
    }),
    [model, observeId, run?.id, openCategory, openExample],
  );

  // The finished run the report list names, while the run's own read loads
  // or fails.
  const listed = !preview && query.listOk ? query.source?.run : null;
  const listedLabel =
    listed && (listed.sample_size ?? listed.analysed_count) != null ? (
      <SampleLabel projectId={observeId} sample={sampleOf(config, listed)} />
    ) : null;

  if (preview === "loading" || (!preview && query.isLoading)) {
    return (
      <>
        <TopicHeader lensPath={lensPath} lensName={lens?.name}>
          {listedLabel ?? <Skeleton variant="text" width={220} />}
        </TopicHeader>
        <LoadingScreen sx={{ minHeight: "60vh" }} />
      </>
    );
  }
  if (preview === "error" || (!preview && query.isError)) {
    return (
      <>
        <TopicHeader lensPath={lensPath} lensName={lens?.name}>
          {listedLabel ?? <UnknownSampleLabel />}
        </TopicHeader>
        <ErrorState title="Could not load topic" onRetry={query.refetch} />
      </>
    );
  }
  // A saved explanation may refer to a retired category or an older
  // report. Never silently substitute a different run for that link.
  if (!preview && requestedRun !== null && run?.id !== requestedRun)
    return (
      <Stack sx={{ p: 3 }} spacing={2}>
        <Alert severity="info">
          The saved sample is unavailable for this topic.
        </Alert>
        <Link component={RouterLink} to={lensPath}>
          Open latest report topics
        </Link>
      </Stack>
    );
  const topic = model.categoriesById.get(topicId);
  if (!run || !topic) {
    return (
      <>
        <TopicHeader
          lensPath={lensPath}
          current={
            <Typography
              variant="s1"
              color="text.primary"
              noWrap
              aria-current="page"
            >
              Not found
            </Typography>
          }
        >
          {run ? (
            <SampleLabel projectId={observeId} sample={sampleOf(config, run)} />
          ) : (
            <NoSampleLabel latestRun={preview ? null : config?.latest_run} />
          )}
        </TopicHeader>
        <EmptyState
          icon="solar:widget-4-linear"
          title={emptyTitle(lens, run, project?.name || "this project")}
          description={
            lens && run
              ? "It may belong to another project, or it was removed."
              : undefined
          }
          action={
            <Button component={RouterLink} to={lensPath} size="small">
              Back to Topics
            </Button>
          }
        />
      </>
    );
  }

  const { busy } = handoffs;
  const noSessions = !topic.stats?.count;
  const sample = sampleOf(config, run);
  const [start, end] = Array.isArray(run.scope?.window) ? run.scope.window : [];
  const requested = searchParams.get("measure");
  const selected = requested === "sentiment" ? "sentiment_avg" : requested;
  const openFixPlan = () => {
    const card = document.getElementById(CLOSE_LOOP_ID);
    card?.scrollIntoView?.({ behavior: "smooth", block: "start" });
    card?.focus?.({ preventScroll: true });
  };

  return (
    <ReportProvider value={context}>
      <TopicHeader
        lensPath={lensPath}
        lensName={lens.name}
        title={explore && !noSessions ? topic.name : undefined}
        current={
          <Tooltip arrow describeChild title={titleTip(topic, sample)}>
            <Typography
              variant="s1"
              color="text.primary"
              noWrap
              tabIndex={0}
              aria-current="page"
            >
              {topic.name}
            </Typography>
          </Tooltip>
        }
      >
        <SampleLabel projectId={observeId} sample={sample} />
        {explore && !noSessions && (
          <TopicWhyButton
            projectId={observeId}
            topicId={topic.id}
            name={topic.name}
            lens={lens.id}
            measure={selected || "resolution_rate"}
            runId={run.id}
            start={start}
            end={end}
          />
        )}
        {canWrite && !noSessions && (closeLoop || explore) && (
          <Button size="small" variant="outlined" onClick={openFixPlan}>
            Fix plan
          </Button>
        )}
        {canWrite && (
          <>
            <Button
              size="small"
              variant="outlined"
              disabled={busy || noSessions}
              onClick={() => handoffs.explain(topic)}
            >
              New report
            </Button>
            <Tooltip
              arrow
              describeChild
              title={
                askDenied
                  ? "Instant eval is an Enterprise feature."
                  : "Asks a yes/no question of each of this topic's sessions."
              }
            >
              {/* A span, so the tooltip still shows while the button is off. */}
              <span>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={busy || noSessions}
                  endIcon={askDenied ? <EnterpriseMark compact /> : undefined}
                  onClick={() => handoffs.check(topic)}
                >
                  Check every session
                </Button>
              </span>
            </Tooltip>
          </>
        )}
      </TopicHeader>
      {handoffs.error && (
        <Alert severity="error" onClose={handoffs.reset} sx={{ mx: 2, mt: 1 }}>
          {handoffs.error}
        </Alert>
      )}
      {explore && !noSessions && (
        <TopicDetailSummary key={topic.id} topic={topic} run={run} />
      )}
      {canWrite && explore && !noSessions && (
        <Suspense fallback={<Skeleton variant="rounded" height={110} />}>
          <TopicFixPlan
            projectId={observeId}
            topic={topic}
            run={run}
            lens={lens.id}
            sample={sample}
            askDenied={askDenied}
            onEval={() => handoffs.check(topic)}
            goal={categoryResolution({ stats: run.result?.totals })}
          />
        </Suspense>
      )}
      {closeLoop && !explore && (
        <CloseLoop
          key={`close-loop-${topicId}`}
          projectId={observeId}
          lensId={lens.id}
          topic={topic}
          config={config}
          run={run}
          sample={sample}
          askDenied={askDenied}
        />
      )}
      {explore && !noSessions ? (
        <TopicBreakdown
          key={`${run.id}-${topicId}`}
          run={run}
          topic={topic}
          openExample={openExample}
          openCategory={openCategory}
        />
      ) : (
        <Box sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
          <CategoryExplorer
            key={topicId}
            categoryId={topicId}
            reportName={config.name}
            run={run}
            lens={config.lens}
            onBack={() => navigate(lensPath)}
            embedded
          />
        </Box>
      )}
      <ExamplePanel
        open={Boolean(exampleId)}
        unitId={exampleId}
        onClose={() => openExample(null)}
      />
    </ReportProvider>
  );
}
