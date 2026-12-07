import React, { useCallback, useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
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
import CategoryExplorer from "src/sections/projects/Insights/CategoryExplorer";
import ExamplePanel from "src/sections/projects/Insights/ExamplePanel";
import { collectRunUnits } from "src/sections/projects/Insights/insightsApi";
import { useCancellable } from "src/sections/projects/Insights/insightsHooks";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { askSeed } from "src/sections/projects/Insights/insightsScope";
import {
  ReportProvider,
  useReportModel,
} from "src/sections/projects/Insights/reportContext";
import { MAX_HANDOVER } from "src/sections/projects/LLMTracing/InstantEval/page/askPopulation";
import {
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { HUB_TABS, hubPath } from "../insightsHubLinks";
import { useTopicsCloseLoopEnabled } from "./closeLoopFlag";
import CloseLoop, { CLOSE_LOOP_ID } from "./topic/CloseLoop";
import { NoSampleLabel, SampleLabel } from "./TopicsOverview";
import { useTopicsOverview } from "./topicsApi";
import { sampleOf, sampleText, topicLens } from "./topicsFromInsights";

// /dashboard/insights/:observeId/topics/:lens/:topicId[?example=<unit>]: one
// topic of a lens's report, read through the report's category view. Its two
// hand-offs stay in the hub. ?state=loading|error|empty previews those states
// (the hub frame leaves a topic page's previews to it). Every state keeps the
// breadcrumb and sample label: while the run's own read loads or fails, the
// label shows the run the report list names; with no list, a skeleton while
// loading and "sample unavailable" on error, never "no sample yet".

/** Ask a yes/no question of every session in the report's scope. */
const checkEverySeed = (run, topic) => ({
  ...askSeed(run.scope, "sessions"),
  unit: "sessions",
  source: "Topics",
  questions: [
    {
      question: `Is this session about “${topic.name}”?`,
      answerType: "yes_no",
    },
  ],
});

/** A new report over the topic's sampled sessions. */
const newReportSeed = (topic, rows) => ({
  unit: "sessions",
  population: rows.slice(0, MAX_HANDOVER).map((row) => ({
    id: row.unit_id,
    time: row.time || "",
    user_id: row.user_id || "",
  })),
  question: `Why do sessions end up in “${topic.name}”?`,
  label: topic.name,
  source: `Topics: ${topic.name}`,
});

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
  <Typography
    variant="s1"
    color="text.secondary"
    sx={{ whiteSpace: "nowrap" }}
  >
    From report · sample unavailable
  </Typography>
);

/** Topics / <lens> / <current> on the left; the sample label and actions. */
function TopicHeader({ lensPath, lensName, current, children }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      columnGap={2}
      rowGap={1}
      sx={{ px: 2, pt: 1 }}
    >
      <Breadcrumbs
        sx={{
          flex: "1 1 240px",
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
      <Stack direction="row" alignItems="center" spacing={1.5}>
        {children}
      </Stack>
    </Stack>
  );
}

TopicHeader.propTypes = {
  lensPath: PropTypes.string.isRequired,
  lensName: PropTypes.string,
  current: PropTypes.node,
  children: PropTypes.node,
};

export default function TopicPage() {
  const { observeId, lens: lensId, topicId } = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const preview = searchParams.get("state");
  const exampleId = searchParams.get("example");
  const lens = topicLens(lensId);
  const query = useTopicsOverview(observeId, lens?.id);
  const run = preview ? null : query.run;
  const config = query.source?.config;
  const model = useReportModel(config, run);
  const collecting = useCancellable("The sessions could not be collected.");
  // Instant eval is Enterprise: without it, Check every session is marked
  // and lands on its upgrade page.
  const askDenied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  const closeLoop = useTopicsCloseLoopEnabled();
  // The hub frame has already loaded the project, so this reads its cache
  // and leaves revalidation to the frame.
  const { data: project } = useGetProjectDetails(observeId, false);
  // An unknown lens leads back to the Topics tab, which picks a lens.
  const topicsPath = hubPath(observeId, HUB_TABS.TOPICS);
  const lensPath = lens
    ? `${topicsPath}?${new URLSearchParams({ lens: lensId })}`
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
    (id) => navigate(paths.dashboard.insightsHub.topic(observeId, lensId, id)),
    [navigate, observeId, lensId],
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

  const busy = collecting.state.status === "busy";
  const bridge = (to, href) => {
    trackEvent(Events.topicsBridgeClicked, {
      project_id: observeId,
      lens: lens.id,
      to,
    });
    navigate(href);
  };
  const checkEverySession = () =>
    bridge(
      "ask",
      askLink(observeId, checkEverySeed(run, topic), { target: "hub" }),
    );
  const newReport = () =>
    collecting.run(async (signal) => {
      const params =
        topic.level === 2
          ? { sub_category_id: topic.id }
          : { category_id: topic.id };
      const rows = await collectRunUnits(run.id, params, signal);
      bridge(
        "reports",
        insightsReportLink(observeId, newReportSeed(topic, rows), {
          target: "hub",
        }),
      );
    });

  const sample = sampleOf(config, run);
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
        {closeLoop && (
          <Button size="small" variant="outlined" onClick={openFixPlan}>
            Fix plan
          </Button>
        )}
        <Button
          size="small"
          variant="outlined"
          disabled={busy || !topic.stats?.count}
          onClick={newReport}
        >
          New report
        </Button>
        <Tooltip
          arrow
          describeChild
          title={
            askDenied
              ? "Instant eval is an Enterprise feature."
              : "Asks a yes/no question of every session in the report's scope."
          }
        >
          <Button
            size="small"
            variant="contained"
            color="primary"
            endIcon={askDenied ? <EnterpriseMark compact /> : undefined}
            onClick={checkEverySession}
          >
            Check every session
          </Button>
        </Tooltip>
      </TopicHeader>
      {collecting.state.status === "error" && (
        <Alert
          severity="error"
          onClose={collecting.reset}
          sx={{ mx: 2, mt: 1 }}
        >
          {collecting.state.error}
        </Alert>
      )}
      {closeLoop && (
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
      <CategoryExplorer
        key={topicId}
        categoryId={topicId}
        reportName={config.name}
        run={run}
        lens={config.lens}
        onBack={() => navigate(lensPath)}
        embedded
      />
      <ExamplePanel
        open={Boolean(exampleId)}
        unitId={exampleId}
        onClose={() => openExample(null)}
      />
    </ReportProvider>
  );
}
