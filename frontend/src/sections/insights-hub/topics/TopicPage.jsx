import React, { useCallback, useEffect, useMemo } from "react";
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
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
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
import { NoSampleLabel, SampleLabel } from "./TopicsOverview";
import { useTopicsOverview } from "./topicsApi";
import { sampleOf, topicLens } from "./topicsFromInsights";

// /dashboard/insights/:observeId/topics/:lens/:topicId[?example=<unit>]: one
// topic of a lens's report, read through the report's category view. Its two
// hand-offs stay in the hub. ?state=empty previews the empty state; the hub
// frame (InsightsHubPage) previews loading and error before this page mounts.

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

const emptyTitle = (lens, run) => {
  if (!lens) return "No such lens";
  if (!run) return "No finished report for this lens";
  return "Topic not in the latest report";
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
  const lensPath = `${hubPath(observeId, HUB_TABS.TOPICS)}?${new URLSearchParams(
    { lens: lensId },
  )}`;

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

  if (!preview && query.isLoading) {
    return <LoadingScreen sx={{ minHeight: "60vh" }} />;
  }
  if (!preview && query.isError) {
    return <ErrorState title="Could not load topic" onRetry={query.refetch} />;
  }
  const topic = model.categoriesById.get(topicId);
  if (!run || !topic) {
    return (
      <EmptyState
        icon="solar:widget-4-linear"
        title={emptyTitle(lens, run)}
        description={
          run ? (
            <SampleLabel projectId={observeId} sample={sampleOf(config, run)} />
          ) : (
            <NoSampleLabel
              latestRun={preview ? null : config?.latest_run}
            />
          )
        }
        action={
          <Button component={RouterLink} to={lensPath} size="small">
            Back to topics
          </Button>
        }
      />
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

  return (
    <ReportProvider value={context}>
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
            // One line: the topic name is cut with an ellipsis, not wrapped.
            "& .MuiBreadcrumbs-ol": { flexWrap: "nowrap" },
            "& .MuiBreadcrumbs-li": { minWidth: 0 },
            "& .MuiBreadcrumbs-li:first-of-type": { flexShrink: 0 },
          }}
        >
          <Link component={RouterLink} to={lensPath} color="text.secondary">
            {lens.name}
          </Link>
          <Typography variant="s1" color="text.primary" noWrap>
            {topic.name}
          </Typography>
        </Breadcrumbs>
        <Stack direction="row" alignItems="center" spacing={1.5}>
          <SampleLabel projectId={observeId} sample={sampleOf(config, run)} />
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
        </Stack>
      </Stack>
      {collecting.state.status === "error" && (
        <Alert
          severity="error"
          onClose={collecting.reset}
          sx={{ mx: 2, mt: 1 }}
        >
          {collecting.state.error}
        </Alert>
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
