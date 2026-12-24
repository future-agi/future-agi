import React, {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import TopicsActionSlot from "../TopicsActionSlot";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { buildApiFilterFromPanelRow } from "src/api/contracts/filter-contract";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useWhyInTopics } from "../why/whyList";
import { topicWhyBody } from "../why/TopicWhyButton";
import { FindTopic, MoreMenu, SortButton } from "./TopicsToolbar";
import { saveCsv, topicsCsv, topicsCsvName } from "./topicsCsv";
import { findTopics, sortTopics, topicQuery } from "./topicsSort";
import { usePreviousReport } from "./compare";
import { useRunUnits } from "./useRunUnits";
import { Choice, ScopeChips, ScopeFilter } from "./TopicsScope";
import { exploreData, VIEWS, withinWindow, shortDay } from "./exploreModel";
import TopicAttention from "./TopicAttention";
import { ExploreTiles, Results } from "./TopicViews";

const ConversationMap = lazy(() => import("./ConversationMap"));
const toolbar = {
  direction: "row",
  alignItems: "center",
  flexWrap: "wrap",
  gap: 0.75,
};
const none = { id: "none", label: "None" };
const noCompare = { id: "off", label: "Off" };
const empty = [];

// Filter text belongs in local component state, never in a location, telemetry
// event or a query key. Ignore stale results, including after a retry.
function useMatchedUnits(runId, rows) {
  const [attempt, retry] = useState(0);
  const [reply, setReply] = useState(null);
  useEffect(() => {
    if (!rows.length) return undefined;
    const controller = new AbortController();
    const { signal } = controller;
    const timer = setTimeout(async () => {
      try {
        const filters = rows.map(buildApiFilterFromPanelRow);
        const response = await axios.post(
          endpoints.project.insightsRunSlice(runId),
          { filters },
          { signal },
        );
        const ids = response.data?.result?.unit_ids;
        if (!Array.isArray(ids)) throw new Error("No session IDs");
        if (!signal.aborted) setReply({ rows, attempt, ids });
      } catch {
        if (!signal.aborted) setReply({ rows, attempt, failed: true });
      }
    }, 300);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [runId, rows, attempt]);
  if (!rows.length) return { ids: null };
  return reply?.rows === rows && reply.attempt === attempt
    ? { ...reply, retry: () => retry((n) => n + 1) }
    : { loading: true };
}

export default function TopicsExplore({
  projectId,
  projectName,
  config,
  run,
  overview,
  lens,
  lenses,
  setLens,
  sort,
  setSort,
  find,
  topicPath,
  onOpen,
  handoffs,
  askDenied,
  sampleLabel,
}) {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const why = useWhyInTopics();
  const canWrite = useCanStartRuns();
  const [rows, setRows] = useState(empty);
  // Where the filter panel shows: the Filter pill, a chip or the chips' "+".
  const [filterAnchor, setFilterAnchor] = useState(null);
  // The applied filters as chips read them, in the rows' order.
  const chipFilters = useMemo(
    () => rows.map(buildApiFilterFromPanelRow),
    [rows],
  );
  const [split, setSplit] = useState("none");
  const [measure, setMeasure] = useState(null);
  const [days, setDays] = useState("all");
  const [compare, setCompare] = useState("prev");
  const section = useRef(null);
  const top = useRef(null);
  const view = VIEWS.find((v) => v.id === params.get("view"))?.id ?? "bars";
  const units = useRunUnits(run.id);
  const matches = useMatchedUnits(run.id, rows);
  const filtered = rows.length > 0 || days !== "all";
  const previous = usePreviousReport(config, run, {
    enabled: !filtered && compare === "prev",
  });
  const baseline =
    compare === "prev" && !filtered && !previous.isError
      ? previous.baseline
      : null;
  const complete =
    !units.isError &&
    Array.isArray(units.data) &&
    units.data.length === overview.totals.sessions;
  const data = complete ? units.data : null;
  const dates = useMemo(
    () =>
      [
        ...new Set(
          overview.topics.flatMap((t) => t.sparkline.map((p) => p.date)),
        ),
      ].sort(),
    [overview],
  );
  const until = dates.at(-1);
  const subset = useMemo(
    () =>
      filtered && data && !matches.loading && !matches.failed
        ? withinWindow(
            data,
            days === "all" ? 0 : Number(days),
            until,
            matches.ids,
          )
        : null,
    [filtered, data, days, until, matches.loading, matches.failed, matches.ids],
  );
  const model = useMemo(
    () =>
      exploreData({
        overview,
        config,
        run,
        units: data,
        measureId: measure,
        subset,
        baseline,
        splitId: split,
        days: Number(days) || 0,
      }),
    [overview, config, run, data, measure, subset, baseline, split, days],
  );
  useEffect(() => {
    if (model.splitBlocked && split !== "none") setSplit("none");
  }, [model.splitBlocked, split]);
  const shown = useMemo(() => {
    const found = findTopics(model.topics, find.query);
    if (sort.id === "resolution")
      return [...found].sort(
        (a, b) =>
          (a.outcomes && a.sessions
            ? a.outcomes.resolved / a.sessions
            : Infinity) -
            (b.outcomes && b.sessions
              ? b.outcomes.resolved / b.sessions
              : Infinity) || b.sessions - a.sessions,
      );
    return sortTopics(found, sort.id);
  }, [model.topics, find.query, sort]);
  const filteredIds = useMemo(
    () => subset?.map((u) => u.unit_id) ?? null,
    [subset],
  );
  const choices = VIEWS.filter(
    (v) =>
      (days !== "1" && dates.length > 1) || !["time", "matrix"].includes(v.id),
  );
  const active = choices.some((v) => v.id === view) ? view : "bars";
  const chooseView = (id) => {
    setSplit("none");
    setParams((prev) => {
      const next = new URLSearchParams(prev);
      if (id === "bars") next.delete("view");
      else next.set("view", id);
      return next;
    });
    top.current?.scrollIntoView?.({ block: "start" });
  };
  const reset = () => {
    setDays("all");
    setRows(empty);
    setSplit("none");
  };
  const dateOptions = [
    {
      id: "all",
      label:
        dates.length > 1
          ? `${shortDay(dates[0])} – ${shortDay(until)}`
          : "Report window",
    },
    ...[7, 3, 1]
      .filter((n) => dates.length > n)
      .map((n) => ({
        id: String(n),
        label: n === 1 ? "Last report day" : `Last ${n} report days`,
      })),
  ];
  const splitOptions = [none, ...model.fields];
  const previousUnavailable = previous.isError || !previous.baseline;
  const comparable =
    !filtered && !["negative_share", "latency_p95"].includes(model.measure.id);
  const compareOptions = [
    noCompare,
    {
      id: "prev",
      label: previous.isLoading
        ? "Checking…"
        : compare === "prev" && previousUnavailable
          ? previous.isError
            ? "Retry comparison"
            : "No earlier report"
          : "Previous report",
      disabled: !comparable || Boolean(previous.isLoading),
    },
  ];
  const exportData = () => {
    const file = topicsCsvName(projectName, projectId, lens.id);
    saveCsv(topicsCsv(model, shown), file);
    enqueueSnackbar(`Exported ${shown.length} topics to ${file}`, {
      variant: "success",
    });
  };
  const blocked = filtered && (!complete || matches.loading || matches.failed);
  const missing = !complete && !units.isLoading;
  const failed = missing || matches.failed;
  const query = topicQuery(find.query);
  const directWhy =
    canWrite &&
    why.on &&
    !filtered &&
    !model.measure.id.startsWith("attr:") &&
    model.measure.id !== "negative_share" &&
    run.scope?.window?.length === 2 &&
    Boolean(
      topicWhyBody({
        projectId,
        topicId: overview.topics[0]?.id,
        lens: lens.id,
        measure: model.measure.id,
        runId: run.id,
        start: run.scope.window[0],
        end: run.scope.window[1],
      }),
    );
  const reportAction = (topic, action) =>
    navigate(
      `${topicPath(topic)}?${new URLSearchParams({ action, measure: model.measure.id })}`,
    );
  const gridProps = {
    topics: shown,
    model,
    lens,
    view: active,
    topicPath,
    onOpen,
    handoffs,
    askDenied,
  };
  return (
    <Stack
      spacing={2.5}
      ref={top}
      sx={{
        px: { xs: 1.5, sm: 3 },
        pb: 4,
        pt: { xs: 1.5, sm: 2.5 },
        minWidth: 0,
      }}
    >
      <Stack gap={1}>
        <Stack {...toolbar}>
          <Choice
            label="Group by"
            value={lens.id}
            options={lenses}
            onSelect={setLens}
          />
          <Choice
            label="View"
            value={active}
            options={choices}
            onSelect={chooseView}
          />
          {active !== "map" && model.measures.length > 0 && (
            <Choice
              label="Measure"
              value={model.measure.id}
              options={model.measures}
              onSelect={setMeasure}
            />
          )}
          {active !== "map" && model.splitBlocked && (
            <Tooltip describeChild title="Needs 100 sessions in the sample">
              <Box component="span" tabIndex={0}>
                <Button
                  size="small"
                  variant="outlined"
                  disabled
                  aria-label="Split by: None"
                >
                  Split by · None
                </Button>
              </Box>
            </Tooltip>
          )}
          {active !== "map" &&
            !model.splitBlocked &&
            splitOptions.length > 1 && (
              <Choice
                label="Split by"
                value={split}
                options={splitOptions}
                onSelect={setSplit}
              />
            )}
          {active !== "map" && comparable && (
            <Choice
              label="Compare"
              value={compare}
              options={compareOptions}
              onSelect={(key) => {
                setCompare(key);
                if (key === "prev" && previous.isError) previous.refetch();
              }}
            />
          )}
          <TopicsActionSlot name="scopeActions">
            {dateOptions.length > 1 && complete && (
              <Choice
                label="Time range"
                value={days}
                options={dateOptions}
                onSelect={(id) => {
                  setDays(id);
                  if (id === "1" && ["time", "matrix"].includes(active))
                    chooseView("bars");
                }}
                icon="solar:calendar-linear"
              />
            )}
            {run.scope?.window?.length === 2 &&
              (complete || rows.length > 0) && (
                <ScopeFilter
                  projectId={projectId}
                  rows={rows}
                  onApply={setRows}
                  anchor={filterAnchor}
                  onAnchor={setFilterAnchor}
                />
              )}
          </TopicsActionSlot>
          <SortButton
            sort={sort}
            measured={overview.topics.some((t) => t.outcomes)}
            onSort={setSort}
          />
          <FindTopic {...find} />
          <Box sx={{ flex: 1 }} />
          {filtered && !blocked && (
            <Typography variant="s1" role="status">
              {formatCount(subset.length)} matched
            </Typography>
          )}
          <Stack
            direction="row"
            alignItems="center"
            gap={0.5}
            flexWrap="wrap"
            sx={{ minWidth: 0 }}
          >
            {sampleLabel}
            {!blocked && shown.length > 0 && <MoreMenu onExport={exportData} />}
          </Stack>
        </Stack>
        <ScopeChips
          rows={rows}
          filters={chipFilters}
          onApply={setRows}
          onAnchor={setFilterAnchor}
        />
      </Stack>
      {handoffs.error && (
        <Alert severity="error" onClose={handoffs.reset}>
          {handoffs.error}
        </Alert>
      )}
      {failed && (
        <Alert
          severity="warning"
          action={
            <Button
              size="small"
              onClick={() =>
                matches.failed ? matches.retry() : units.refetch()
              }
            >
              Retry
            </Button>
          }
        >
          {matches.failed
            ? "Could not apply these filters."
            : filtered
              ? "The full sample is unavailable."
              : "Session details unavailable. Showing report totals."}
        </Alert>
      )}
      {blocked ? (
        failed ? (
          <Button onClick={reset}>Clear filters</Button>
        ) : (
          <Skeleton variant="rounded" height={280} />
        )
      ) : !shown.length ? (
        <Stack alignItems="center" gap={1} sx={{ py: 6 }}>
          <Typography variant="m3" role="status">
            {query ? "No matching topics" : "No topics match these filters"}
          </Typography>
          <Button size="small" onClick={query ? find.onClear : reset}>
            {query ? "Clear search" : "Clear filters"}
          </Button>
        </Stack>
      ) : active === "map" ? (
        <Suspense fallback={<Skeleton variant="rounded" height={440} />}>
          <ConversationMap
            topics={model.topics}
            shown={shown}
            run={run}
            unitIds={filteredIds}
            onOpenTopic={onOpen}
            onOpenExample={(topic, id) =>
              navigate(
                `${topicPath(topic)}?${new URLSearchParams({ example: id })}`,
              )
            }
          />
        </Suspense>
      ) : (
        <>
          {active === "bars" && !model.splits.length && !query && (
            <TopicAttention
              topics={shown}
              measure={model.measure}
              onOpen={onOpen}
              onExplain={
                !canWrite || filtered || directWhy
                  ? undefined
                  : handoffs.explain
              }
              onWhy={directWhy ? (t) => reportAction(t, "why") : undefined}
              onFix={
                canWrite && !filtered
                  ? (t) => reportAction(t, "simulate")
                  : undefined
              }
              onCompare={
                model.splitBlocked
                  ? undefined
                  : (key) => {
                      const i = run.settings.attributes
                        .filter((a) => a?.key)
                        .findIndex((a) => a.key === key);
                      if (i >= 0) setSplit(`attribute-${i}`);
                    }
              }
              busy={handoffs.busy}
              onMore={() => {
                section.current?.scrollIntoView?.({
                  behavior: "smooth",
                  block: "start",
                });
                section.current?.focus({ preventScroll: true });
              }}
            />
          )}
          {filtered && (
            <Typography variant="s1" color="text.secondary">
              Topic links open the full report.
            </Typography>
          )}
          <Results key={`${active}-${split}`} {...gridProps} />
          {active === "bars" && (
            <ExploreTiles
              sectionRef={section}
              topics={shown}
              views={choices}
              onView={chooseView}
            />
          )}
        </>
      )}
    </Stack>
  );
}
TopicsExplore.propTypes = {
  projectId: PropTypes.string.isRequired,
  projectName: PropTypes.string,
  config: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  overview: PropTypes.object.isRequired,
  lens: PropTypes.object.isRequired,
  lenses: PropTypes.array.isRequired,
  setLens: PropTypes.func.isRequired,
  sort: PropTypes.object.isRequired,
  setSort: PropTypes.func.isRequired,
  find: PropTypes.object.isRequired,
  topicPath: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
  handoffs: PropTypes.object.isRequired,
  askDenied: PropTypes.bool,
  sampleLabel: PropTypes.node,
};
