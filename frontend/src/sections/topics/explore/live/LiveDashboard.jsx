import React, {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import TopicsActionSlot from "../../TopicsActionSlot";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  IconButton,
  LinearProgress,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import { paths } from "src/routes/paths";
import { enqueueSnackbar } from "notistack";
import { useLiveCohort } from "./liveCohort";
import {
  formatCount,
  formatPercent,
  formatWhen,
} from "src/sections/projects/Insights/insightsFormat";
import { useWhyInTopics } from "../../why/whyList";
import { defaultMeasureId } from "../measures";
import { unitWords } from "../api/configApi";
import { Choice, ScopeFilter } from "../TopicsScope";
import { FindTopic, MoreMenu, SortButton } from "../TopicsToolbar";
import { findTopics, topicQuery } from "../topicsSort";
import { saveCsv, topicsCsvName } from "../topicsCsv";
import { useTopicsRefetchInterval } from "../useTopicsRefetchInterval";
import TopicAttention from "../TopicAttention";
import { Results } from "../TopicViews";
import { VIEWS } from "../exploreModel";
import { useLiveRead } from "./liveApi";
import {
  PERIODS,
  BASELINES,
  DIAGNOSTICS,
  LIVE_SORTS,
  DEFAULT_SORT,
  reportWindow,
  liveLenses,
  measureChoices,
  scopeParams,
  liveTopicPath,
  liveRows,
  rankedHighlights,
  liveCsv,
} from "./liveModel";
import LiveReview from "./LiveReview";
import LiveTiles from "./LiveTiles";
import LiveInsights from "./LiveInsights";

const LiveMap = lazy(() => import("./LiveMap"));
const LiveSplit = lazy(() => import("./LiveSplit"));
const row = {
  direction: "row",
  alignItems: "center",
  flexWrap: "wrap",
  gap: 1,
};
const loading = (
  <Skeleton variant="rounded" height={290} aria-label="Loading topics" />
);
const fields = (config) => config.lenses?.some((l) => l.map_only);
const selected = (list, id) => list.find((i) => i.id === id) ?? list[0];
const asNumber = (n) => (Number.isFinite(n) ? formatCount(n) : "–");

function Status({
  config,
  onSettings,
  canWrite,
  onRefresh,
  onReview,
  onReport,
}) {
  const words = unitWords(config);
  const {
    sessions_sorted: sorted,
    sessions_total: total,
    last_sorted_at: at,
  } = config.coverage ?? {};
  const backfill = config.status === "backfilling";
  const paused = config.status === "paused_credits";
  const { done = 0, total: scheduled } = config.backfill ?? {};
  const title = paused
    ? "Paused · monthly credit limit"
    : backfill
      ? "Sorting"
      : "Live";
  const evidence = Number.isFinite(sorted)
    ? `${asNumber(sorted)}${Number.isFinite(total) ? ` of ${asNumber(total)}` : ""} ${words.many} sorted`
    : "Coverage pending";
  return (
    <Stack gap={1}>
      <Stack {...row}>
        <Tooltip
          title={
            at ? `Last sorted · ${formatWhen(at)}` : "No completed batch yet"
          }
        >
          <Stack direction="row" gap={0.75} alignItems="center">
            <Box
              sx={{
                height: 7,
                width: 7,
                borderRadius: "50%",
                bgcolor: paused
                  ? "warning.main"
                  : backfill
                    ? "info.main"
                    : "success.main",
              }}
            />
            <Typography variant="s1" sx={{ fontWeight: 500 }}>
              {title}
            </Typography>
          </Stack>
        </Tooltip>
        <Typography variant="s1" color="text.secondary" role="status">
          {backfill
            ? `${asNumber(done)}${scheduled ? ` / ${asNumber(scheduled)}` : ""} ${words.many}`
            : evidence}
        </Typography>
        {config.coverage_rate < 1 && (
          <Typography variant="s1" color="text.secondary">
            {formatPercent(config.coverage_rate)} coverage
          </Typography>
        )}
        {config.reading_mode === "basic" && (
          <Tooltip title="Grouping without model calls">
            <Typography variant="s1" color="text.secondary">
              Basic
            </Typography>
          </Tooltip>
        )}
        <Box sx={{ flex: 1 }} />
        <Button color="inherit" size="small" onClick={onReport}>
          Saved reports
        </Button>
        <Button
          color="inherit"
          size="small"
          onClick={onReview}
          disabled={backfill || paused}
          aria-label="Review suggestions"
        >
          Review
          {config.review_count ? ` · ${formatCount(config.review_count)}` : ""}
        </Button>
        <Tooltip title="Refresh">
          <IconButton
            size="small"
            aria-label="Refresh topics"
            onClick={onRefresh}
          >
            <Iconify icon="solar:refresh-linear" width={16} />
          </IconButton>
        </Tooltip>
        {canWrite && (
          <Tooltip title="Topics settings">
            <IconButton
              aria-label="Topics settings"
              size="small"
              onClick={onSettings}
            >
              <Iconify icon="solar:settings-linear" width={17} />
            </IconButton>
          </Tooltip>
        )}
      </Stack>
      {backfill && (
        <LinearProgress
          aria-label="Sorting progress"
          variant={scheduled ? "determinate" : "indeterminate"}
          value={
            scheduled ? Math.min(100, (100 * done) / scheduled) : undefined
          }
        />
      )}
      {paused && canWrite && (
        <Alert
          severity="warning"
          action={<Button onClick={onSettings}>Review limit</Button>}
        >
          Sorting paused. Existing results remain available.
        </Alert>
      )}
    </Stack>
  );
}
Status.propTypes = {
  config: PropTypes.object.isRequired,
  onSettings: PropTypes.func.isRequired,
  canWrite: PropTypes.bool,
  onReview: PropTypes.func,
  onRefresh: PropTypes.func.isRequired,
  onReport: PropTypes.func.isRequired,
};

// A backfill has no readable overview yet. The config query polls while
// sorting, so only mount the data queries after the worker has committed.
export default function LiveDashboard(props) {
  const { config, canWrite, onSettings, onReport, onRefresh } = props;
  const [params, setParams] = useSearchParams();
  const cohort = params.get("cohort");
  const selection = useLiveCohort(props.projectId, cohort);
  if (selection.missing)
    return (
      <Alert
        severity="warning"
        sx={{ m: 3 }}
        action={
          <Button
            color="inherit"
            onClick={() => {
              const next = new URLSearchParams(params);
              next.delete("cohort");
              setParams(next, { replace: true });
            }}
          >
            Clear filters
          </Button>
        }
      >
        This selection is unavailable. Reapply your filters in this tab.
      </Alert>
    );
  if (config.status !== "backfilling")
    return <ReadyDashboard {...props} cohort={cohort} selection={selection} />;
  return (
    <Stack gap={2} sx={{ px: { xs: 1.5, sm: 3 }, pt: 2, pb: 4, minWidth: 0 }}>
      <Status
        config={config}
        canWrite={canWrite}
        onSettings={onSettings}
        onReport={onReport}
        onReview={null}
        onRefresh={onRefresh}
      />
      <Stack alignItems="center" spacing={1} sx={{ py: 5 }} role="status">
        <Iconify icon="solar:widget-4-linear" width={28} />
        <Typography component="h2" sx={{ fontSize: 16, fontWeight: 600 }}>
          Finding your first topics
        </Typography>
        <Typography variant="s1" color="text.secondary">
          You can leave this page while sorting continues.
        </Typography>
      </Stack>
      <Box aria-hidden="true">{loading}</Box>
    </Stack>
  );
}

function ReadyDashboard({
  projectId,
  cohort,
  selection,
  config,
  canWrite,
  onSettings,
  onReport,
  onRefresh,
}) {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const why = useWhyInTopics();
  const [review, setReview] = useState(false);
  const [finding, setFinding] = useState(false);
  const [query, setQuery] = useState("");
  const [split, setSplit] = useState(null);
  const { rows, filters } = selection;
  const setRows = (nextRows) => {
    try {
      if (nextRows.length && !selection.save)
        throw new Error("Missing project scope");
      const key = nextRows.length ? selection.save(nextRows) : null;
      const next = new URLSearchParams(params);
      if (key) next.set("cohort", key);
      else next.delete("cohort");
      setParams(next);
    } catch {
      enqueueSnackbar(
        "Could not apply these filters. Your selection is unchanged.",
        {
          variant: "error",
        },
      );
    }
  };
  const [applied, setApplied] = useState(rows);
  // Align each auto-refresh to a shared 30-second window. Different
  // viewers can reuse one overview while manual refresh remains immediate.
  const [stamp, setStamp] = useState(
    () => Math.floor(Date.now() / 30000) * 30000,
  );
  const section = useRef(null);
  const top = useRef(null);
  const interval = useTopicsRefetchInterval(projectId);
  const refreshEvery = interval;
  useEffect(() => {
    if (!refreshEvery) return undefined;
    const timer = setInterval(() => {
      if (!document.hidden) setStamp(Math.floor(Date.now() / 30000) * 30000);
    }, refreshEvery);
    return () => clearInterval(timer);
  }, [refreshEvery]);
  useEffect(() => {
    if (!rows.length) {
      setApplied(rows);
      return undefined;
    }
    const timer = setTimeout(() => setApplied(rows), 350);
    return () => clearTimeout(timer);
  }, [rows]);
  const filtering = rows !== applied;
  const basic = config.reading_mode === "basic";
  const lenses = liveLenses(config).filter((l) => !basic || l.id !== "feel");
  const lens = selected(lenses, params.get("lens"));
  const lensId = lens?.id;
  const compare = selected(BASELINES, params.get("compare"));
  const sort = selected(LIVE_SORTS, params.get("sort")) ?? DEFAULT_SORT;
  const options = [
    ...VIEWS.filter((v) => v.id !== "map" || fields(config)).map((v) =>
      basic && v.id === "bars" ? { ...v, label: "Session bars" } : v,
    ),
    ...DIAGNOSTICS.filter(
      (v) => !basic || !["evals", "silent", "fixfirst"].includes(v.id),
    ),
  ];
  const view = selected(options, params.get("view")).id;
  const map = view === "map";
  const volumeView = view === "time" || view === "matrix";
  const periodsAvailable =
    volumeView || map
      ? PERIODS.filter((period) => period.id !== "30")
      : PERIODS;
  const days = params.get("days");
  const periods = selected(
    periodsAvailable,
    days === "30" && (volumeView || map) ? "14" : days,
  );
  const date = reportWindow(periods.id, stamp);
  const diagnostic = DIAGNOSTICS.some((entry) => entry.id === view);
  const grid = !map && !diagnostic;
  const choices = useLiveRead(
    "measures",
    { project_id: projectId, lens: lensId },
    Boolean(lensId) && !map && !volumeView,
  );
  const measures = measureChoices(
    choices.isError ? null : choices.data,
    null,
    basic,
  );
  const preferred = params.get("measure");
  // Basic sorting identifies errors, but it cannot infer successful resolution.
  const measure =
    measures.find((m) => m.id === preferred)?.id ||
    (basic ? "error_share" : choices.data?.default || defaultMeasureId(lensId));
  const scope = scopeParams({
    projectId,
    lens: lensId,
    range: date,
    measure,
    filters,
    compare: compare.id,
  });
  const enabled = Boolean(lens) && !filtering;
  const overview = useLiveRead(
    "overview",
    { ...scope, sort: sort.id, with_why: why.on ? 1 : 0 },
    enabled && grid,
  );
  const showHero = view === "bars" && !split && !topicQuery(query);
  const changes = useLiveRead(
    "changes",
    scope,
    enabled &&
      showHero &&
      !(basic && measure === "error_share") &&
      !overview.isError &&
      Boolean(overview.data?.topics?.length),
  );
  const breakDown = useLiveRead(
    "split",
    {
      project_id: projectId,
      lens: lensId,
      ...date,
      measure,
      filters,
      property: split,
    },
    enabled && grid && Boolean(split),
  );
  const source = overview.data;
  const breakdown = split && !breakDown.isError ? breakDown.data : null;
  const cards = !showHero || changes.isError ? null : changes.data;
  const topics = useMemo(
    () => liveRows(source, cards, breakdown, basic, Number(periods.id)),
    [source, cards, breakdown, basic, periods.id],
  );
  const shown = useMemo(() => findTopics(topics, query), [topics, query]);
  const columns = breakdown?.values?.map((item) => item.label || item.v) ?? [];
  const goalCards = rankedHighlights(shown, cards, measure);
  const reading = measures.find((m) => m.id === measure) ?? source?.measure;
  const change = (updates) =>
    setParams((before) => {
      const next = new URLSearchParams(before);
      for (const [key, value] of Object.entries(updates)) {
        if (!value) next.delete(key);
        else next.set(key, value);
      }
      return next;
    });
  const chooseView = (id) => {
    change({ view: id === "bars" ? null : id });
    setSplit(null);
    setQuery("");
    setFinding(false);
    top.current?.scrollIntoView?.({ block: "start" });
  };
  const topicPath = (topic) =>
    liveTopicPath({ ...scope, basic, cohort }, topic);
  const open = (topic, action, example) => {
    if (action === "why" && topic.why?.explanation_id && !filters.length) {
      navigate(
        paths.dashboard.insightsHub.why(projectId, topic.why.explanation_id),
      );
      return;
    }
    navigate(
      liveTopicPath({ ...scope, basic, cohort }, topic, action, example),
    );
  };
  const whyOn =
    canWrite &&
    why.on &&
    !measure.startsWith("attr:") &&
    measure !== "thumbs_down_rate";
  const handoffs = {
    live: true,
    busy: false,
    whyOn,
    explain: (topic) => open(topic, "why"),
    check: (topic) => open(topic, "fix"),
  };
  const jump = () => {
    section.current?.scrollIntoView?.({ behavior: "smooth", block: "start" });
    section.current?.focus({ preventScroll: true });
  };
  const model = { ...source, splits: columns, source: "live", basic };
  const download = () => {
    saveCsv(
      liveCsv(model, shown, scope),
      topicsCsvName(null, projectId, lensId),
    );
    enqueueSnackbar(`Exported ${formatCount(shown.length)} topics`, {
      variant: "success",
    });
  };
  let body;
  if (!lens)
    body = <Alert severity="info">There are no active groupings.</Alert>;
  else if (filtering) body = loading;
  else if (map)
    body = (
      <Suspense fallback={loading}>
        <LiveMap
          scope={scope}
          basic={basic}
          days={periods.id}
          query={query}
          onOpen={(t) => open(t)}
          onReview={() => setReview(true)}
          onExample={(t, id) => open(t, null, id)}
        />
      </Suspense>
    );
  else if (diagnostic)
    body = (
      <LiveInsights
        key={view + "-" + lensId}
        scope={scope}
        measure={reading ?? { id: measure, unit: "pct" }}
        view={view}
        onView={chooseView}
        onOpen={open}
      />
    );
  else if (overview.isError || (!overview.isLoading && !source))
    body = (
      <ErrorState
        title="Could not read live topics"
        onRetry={overview.refetch}
      />
    );
  else if (overview.isLoading || (split && breakDown.isLoading)) body = loading;
  else if (split && breakDown.isError)
    body = (
      <ErrorState
        title="Could not compare groups"
        onRetry={breakDown.refetch}
      />
    );
  else if (breakdown?.blocked)
    body = (
      <Alert
        severity="info"
        action={<Button onClick={() => setSplit(null)}>Clear split</Button>}
      >
        {breakdown.blocked.message}
      </Alert>
    );
  else if (!shown.length)
    body = (
      <Stack gap={1} alignItems="center" sx={{ py: 6 }}>
        <Typography variant="m3">
          {query ? "No matching topics" : "No topics in this period"}
        </Typography>
        {query ? (
          <Button onClick={() => setQuery("")}>Clear search</Button>
        ) : rows.length > 0 ? (
          <Button onClick={() => setRows([])}>Clear filters</Button>
        ) : (
          <Button color="inherit" onClick={onReport}>
            Open saved reports
          </Button>
        )}
      </Stack>
    );
  else
    body = (
      <>
        {showHero && (
          <TopicAttention
            topics={shown}
            ranked={goalCards}
            measure={model.measure}
            onOpen={(t) => open(t)}
            onWhy={whyOn ? handoffs.explain : undefined}
            onFix={canWrite ? (t) => open(t, "simulate") : undefined}
            onMore={jump}
          />
        )}
        {breakdown?.note && (
          <Typography variant="s1" color="text.secondary">
            {breakdown.note}
          </Typography>
        )}
        {filters.length > 0 && (
          <Typography variant="s1" color="text.secondary">
            Topic details keep these filters in this tab.
          </Typography>
        )}
        <Results
          key={lensId + view}
          topics={shown}
          model={model}
          view={view}
          lens={lens}
          topicPath={topicPath}
          onOpen={(t) => open(t)}
          handoffs={handoffs}
        />
        {view === "bars" && (
          <Stack gap={1.5} ref={section} tabIndex={-1} sx={{ outline: 0 }}>
            <Typography variant="m3" component="h2" sx={{ fontWeight: 600 }}>
              Explore
            </Typography>
            <LiveTiles options={options} topics={shown} onView={chooseView} />
          </Stack>
        )}
      </>
    );
  return (
    <Stack
      ref={top}
      gap={2}
      sx={{ px: { xs: 1.5, sm: 3 }, pt: 2, pb: 4, minWidth: 0 }}
    >
      <Status
        config={config}
        canWrite={canWrite}
        onSettings={onSettings}
        onRefresh={() => {
          setStamp(Date.now());
          onRefresh();
        }}
        onReview={() => setReview(true)}
        onReport={onReport}
      />
      <Stack {...row}>
        {lens && (
          <Choice
            label="Group by"
            options={lenses}
            value={lens.id}
            onSelect={(id) => {
              setSplit(null);
              change({ lens: id, measure: null });
            }}
          />
        )}
        <Choice
          label="View"
          options={options}
          value={view}
          onSelect={chooseView}
        />
        {!map &&
          !volumeView &&
          measures.length > 0 &&
          (!diagnostic || ["moved", "hurt"].includes(view)) && (
            <Choice
              label="Measure"
              value={measure}
              options={measures}
              onSelect={(id) => change({ measure: id })}
            />
          )}
        {grid && (
          <Suspense fallback={null}>
            <LiveSplit
              scope={scope}
              value={split}
              onSelect={(property) => {
                setSplit(property);
                if (property && view !== "bars") change({ view: null });
              }}
            />
          </Suspense>
        )}
        {!map &&
          !split &&
          (view === "bars" || view === "table" || view === "moved") && (
            <Choice
              label="Compare"
              options={BASELINES}
              value={compare.id}
              onSelect={(id) => change({ compare: id })}
            />
          )}
        <TopicsActionSlot name="scopeActions">
          <Choice
            label="Time range"
            icon="solar:calendar-linear"
            options={periodsAvailable}
            value={periods.id}
            onSelect={(days) => change({ days })}
          />
          <ScopeFilter
            projectId={projectId}
            rows={rows}
            onApply={setRows}
            unit={config.unit}
          />
        </TopicsActionSlot>
        {grid && (
          <SortButton
            sort={sort}
            options={LIVE_SORTS}
            onSort={(id) => change({ sort: id })}
          />
        )}
        {!diagnostic && (
          <FindTopic
            open={finding || Boolean(query)}
            query={query}
            onOpen={() => setFinding(true)}
            onQuery={setQuery}
            onClear={() => {
              setFinding(false);
              setQuery("");
            }}
          />
        )}
        {grid &&
          !overview.isError &&
          shown.length > 0 &&
          !filtering &&
          (!split || (!!breakdown && !breakdown.blocked)) && (
            <MoreMenu onExport={download} />
          )}
      </Stack>
      {body}
      {review && (
        <LiveReview projectId={projectId} onClose={() => setReview(false)} />
      )}
    </Stack>
  );
}
LiveDashboard.propTypes = {
  projectId: PropTypes.string.isRequired,
  config: PropTypes.object.isRequired,
  canWrite: PropTypes.bool,
  onSettings: PropTypes.func.isRequired,
  onReport: PropTypes.func.isRequired,
  onRefresh: PropTypes.func.isRequired,
};

ReadyDashboard.propTypes = {
  ...LiveDashboard.propTypes,
  cohort: PropTypes.string,
  selection: PropTypes.object.isRequired,
};
