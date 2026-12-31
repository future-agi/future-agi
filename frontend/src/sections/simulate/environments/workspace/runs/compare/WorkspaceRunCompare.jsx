import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  useNavigate,
  useOutletContext,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Fade,
  LinearProgress,
  Pagination,
  Stack,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { FilterPanel } from "src/components/filter-panel";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import {
  MAX_COMPARE_RUNS,
  isWaitingForRun,
  useCompareRuns,
} from "src/api/simulate-environments/compareRuns";
import { useEnvironmentRuns } from "src/api/simulate-environments/runs";

import SectionCard from "../../../components/SectionCard";
import EmptyState from "../../../components/EmptyState";
import { COMPARE_COPY } from "../../workspace.constants";
import {
  TraceColumnsPicker,
  TraceGroupByPicker,
} from "../detail/trace/TracePickers";
import {
  SCENARIO_CHIPS,
  VOICE_ONLY_COLUMNS,
  compactHiddenSx,
  isChatRun,
  toolbarButtonSx,
} from "../detail/trace/traceTable.constants";
import {
  buildTraceFilterFields,
  countFilterValues,
  panelResultToFilters,
  statusChipOf,
  toServerFilters,
  withStatusChip,
} from "../detail/trace/traceFilters";
import StatusFilterChips from "../detail/trace/StatusFilterChips";
import CallDrawer from "../detail/CallDrawer";
import CompareRunPills from "./CompareRunPills";
import CompareScoreChart from "./CompareScoreChart";
import CompareGrid, { CompareGridSkeleton } from "./CompareGrid";
import CompareTableBar from "./CompareTableBar";
import MustPassBanner from "./MustPassBanner";
import VersionChangesNotice from "./version_changes_notice";
import CompareRowDrawer from "./CompareRowDrawer";
import { compareRunName } from "./compareCells";
import {
  FIGURE_COLUMNS,
  MIN_COMPARE_RUNS,
  defaultFigureColumns,
  parseRunIds,
} from "./compare.constants";

// Enough runs for the Add run menu to offer every recent finished run.
const ADD_RUN_PAGE_SIZE = 50;
// The page box's padding, top and bottom.
const PAGE_PADDING_PX = 32;

// Colour ranks by run number, lowest first; a run with no number goes last.
const colorRanks = (runs) =>
  new Map(
    [...runs]
      .sort(
        (a, b) =>
          (a.ordinal ?? Infinity) - (b.ordinal ?? Infinity) ||
          String(a.id).localeCompare(String(b.id)),
      )
      .map((run, rank) => [run.id, rank]),
  );

/**
 * Runs compared scenario by scenario, at
 * `environments/:envId/compare?runs=a,b,c` (the first is the baseline). The
 * toolbar, columns and cells are the run detail calls table's.
 */

export function RunCompare({ env, envState }) {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const runIds = useMemo(
    () => parseRunIds(params.get("runs"), MAX_COMPARE_RUNS),
    [params],
  );
  const [groupBy, setGroupBy] = useState("goal");
  const [filters, setFilters] = useState({});
  const [filterAnchor, setFilterAnchor] = useState(null);
  const [page, setPage] = useState(1);
  const [visibleColumns, setVisibleColumns] = useState(defaultFigureColumns);
  const [hiddenEvals, setHiddenEvals] = useState(() => new Set());
  const [showDiff, setShowDiff] = useState(false);
  const [chartEvalId, setChartEvalId] = useState(null);
  const [openRowSnapshot, setOpenRowSnapshot] = useState(null);
  const [openTrial, setOpenTrial] = useState(null);
  const [numbersFor, setNumbersFor] = useState(null);
  const [openCall, setOpenCall] = useState(null);
  // The card is capped at the page's visible height, so the table scrolls in
  // its own box: its head stays pinned and its scrollbar and pager in reach.
  const [scroller, setScroller] = useState(null);
  const [cardMaxHeight, setCardMaxHeight] = useState(null);
  useEffect(() => {
    if (!scroller) return undefined;
    const fit = () => setCardMaxHeight(scroller.clientHeight - PAGE_PADDING_PX);
    fit();
    const ro =
      typeof ResizeObserver !== "undefined" ? new ResizeObserver(fit) : null;
    ro?.observe(scroller);
    return () => ro?.disconnect();
  }, [scroller]);

  const { allowed: liveViewEnabled } = useFeatureAllowed(
    CAPABILITY.SIMULATE_LIVE_VIEW,
  );
  const serverFilters = useMemo(() => toServerFilters(filters), [filters]);
  const {
    data: answered,
    error: answeredError,
    isPending: isUnanswered,
    isPlaceholderData,
  } = useCompareRuns(env.id, runIds, {
    page,
    filters: serverFilters,
    groupBy,
    ...(liveViewEnabled ? { liveViewEnabled: true } : {}),
  });
  // Asking again clears a refusal until the next answer, every few seconds
  // while a run is graded. It stays up meanwhile: neither a skeleton nor the
  // rows of an earlier question may stand in for it.
  const isAsking = isUnanswered || isPlaceholderData;
  const asked = JSON.stringify([runIds, page, serverFilters, groupBy]);
  const refusalRef = useRef({ asked: "", error: null });
  if (!isAsking || refusalRef.current.asked !== asked)
    refusalRef.current = { asked, error: answeredError };
  const error = answeredError ?? refusalRef.current.error;
  const data = isPlaceholderData && error ? undefined : answered;
  const isPending = isUnanswered && !error;
  // A failed refetch keeps the comparison it already has on screen.
  const failed = !!error && !data;

  const { runs: recentRuns = [] } = useEnvironmentRuns(env, envState, {
    page: 0,
    pageSize: ADD_RUN_PAGE_SIZE,
  });
  const candidates = recentRuns.filter(
    (r) =>
      r.executionId &&
      r.runState === "finished" &&
      !runIds.includes(r.executionId),
  );

  const setRuns = (ids) => {
    const next = new URLSearchParams(params);
    next.set("runs", ids.join(","));
    setParams(next, { replace: true });
    setPage(1);
  };
  const back = () =>
    navigate(
      paths.dashboard.simulate.environments.workspaceTab(env.id, "runs"),
    );

  // A refused comparison has no runs: the URL's, as the runs list knows them,
  // so the refused one can still be named and removed. Kept apart so a runs
  // list poll leaves a loaded comparison's runs, and its table, alone.
  const refusedRuns = useMemo(() => {
    if (!failed) return [];
    const ranks = colorRanks(
      runIds.map((id) => ({
        id,
        ordinal: recentRuns.find((r) => r.executionId === id)?.ordinal,
      })),
    );
    return runIds.map((id, i) => {
      const known = recentRuns.find((r) => r.executionId === id);
      return {
        id,
        colorIndex: ranks.get(id),
        ordinal: known?.ordinal ?? null,
        isBaseline: i === 0,
        agentLabel: known?.agentVersion ?? null,
        environmentLabel: null,
        passRate: known?.passRate == null ? null : Math.round(known.passRate),
      };
    });
  }, [failed, runIds, recentRuns]);
  // Each run's colour goes by its run number, not its place, so a new
  // baseline doesn't repaint the runs.
  const loadedRuns = useMemo(() => {
    if (!data?.runs) return null;
    const ranks = colorRanks(data.runs);
    return data.runs.map((run) => ({ ...run, colorIndex: ranks.get(run.id) }));
  }, [data]);
  const runs = loadedRuns ?? refusedRuns;
  // The runs whose results against the baseline don't mean better or worse.
  const notComparable = (loadedRuns ?? [])
    .filter((run) => run.comparable === false)
    .map((run) => (run.ordinal != null ? run.ordinal : compareRunName(run)));
  // The run the server refused, as a refused comparison names it.
  const refused = failed
    ? runs.find((r) => r.id === error?.execution_id) ?? null
    : null;
  const columns = useMemo(() => data?.columns ?? [], [data]);
  const evals = useMemo(
    () =>
      columns
        .filter((c) => c.group === "Evaluations")
        .map((c) => ({ id: c.key, name: c.label })),
    [columns],
  );
  const subGoalEvals = useMemo(
    () =>
      columns
        .filter((c) => c.group === "Sub-goal Results")
        .map((c) => ({
          id: c.key,
          name: c.label,
          kind: "sub_goal",
          ...(c.subjectKind ? { subjectKind: c.subjectKind } : {}),
          ...(c.subject ? { subject: c.subject } : {}),
          ...(c.workerId ? { workerId: c.workerId } : {}),
        })),
    [columns],
  );
  const shownEvals = useMemo(
    () => evals.filter((e) => !hiddenEvals.has(e.id)),
    [evals, hiddenEvals],
  );
  // Every catalog eval and sub-goal has bands; only one some run scored is
  // worth charting.
  const chartEvals = [...evals, ...subGoalEvals].filter((e) =>
    runs.some((run) => run.histograms?.[e.id]?.some((n) => n > 0)),
  );
  const chartEval =
    chartEvals.find((e) => e.id === chartEvalId)?.id ?? chartEvals[0]?.id;

  // A chat comparison has no voice metrics; Scenario is the row's own column.
  const chatOnly =
    runs.length > 0 &&
    runs.every((run) =>
      isChatRun(
        run.agentType,
        (data?.rows ?? []).flatMap((row) => row.calls[run.id] ?? []),
      ),
    );
  const hiddenColumns = useMemo(
    () => new Set(chatOnly ? VOICE_ONLY_COLUMNS : []),
    [chatOnly],
  );
  const shownColumns = useMemo(
    () => new Set([...visibleColumns].filter((k) => !hiddenColumns.has(k))),
    [visibleColumns, hiddenColumns],
  );

  // Each facet, not the object: a missing one defaults to a new object per render.
  const {
    goal: goalFacet,
    sub_goal: subGoalFacet,
    persona: personaFacet,
    age: ageFacet,
    attack: attackFacet,
    task: taskFacet,
  } = data?.facets ?? {};
  const levelLabels = data?.levelLabels;
  const hasScenarioChips = !!data?.scenarioStatusCounts;
  const filterFields = useMemo(
    () =>
      buildTraceFilterFields(
        {
          goal: goalFacet,
          sub_goal: subGoalFacet,
          persona: personaFacet,
          age: ageFacet,
          attack: attackFacet,
          task: taskFacet,
        },
        levelLabels,
        { scenarioResult: hasScenarioChips },
      ),
    [
      hasScenarioChips,
      goalFacet,
      subGoalFacet,
      personaFacet,
      ageFacet,
      attackFacet,
      taskFacet,
      levelLabels,
    ],
  );
  const filterCount = countFilterValues(filters);
  // Counted under every filter but status: scenarios by result once the
  // server counts them, every run's calls before that.
  const scenarioStatusCounts = data?.scenarioStatusCounts ?? null;
  const chipKey = scenarioStatusCounts ? "scenario_result" : "status";
  const statusCounts = useMemo(() => {
    if (scenarioStatusCounts) {
      return {
        all: Object.values(scenarioStatusCounts).reduce((a, n) => a + n, 0),
        ...scenarioStatusCounts,
      };
    }
    const counts = { all: 0 };
    runs.forEach((run) =>
      Object.entries(run.statusCounts ?? {}).forEach(([key, n]) => {
        counts[key] = (counts[key] ?? 0) + n;
        counts.all += n;
      }),
    );
    return counts;
  }, [runs, scenarioStatusCounts]);

  // A refetch can leave fewer pages than the one shown: go to the last.
  useEffect(() => {
    if (data && !isPlaceholderData && page > data.totalPages) {
      setPage(data.totalPages);
    }
  }, [data, isPlaceholderData, page, setPage]);

  // A trial line opens its scenario on that trial; the scenario line on its first.
  const openRowFor = useCallback((row, trialIndex = null) => {
    setOpenRowSnapshot(row);
    setOpenTrial(trialIndex);
  }, []);
  const rows = data?.rows ?? [];
  // A poll can move the open row off this page, filter or group; the drawer
  // keeps its last copy until the user closes it.
  const freshOpenRow = openRowSnapshot
    ? rows.find((r) => r.rowId === openRowSnapshot.rowId)
    : null;
  useEffect(() => {
    if (freshOpenRow) setOpenRowSnapshot(freshOpenRow);
  }, [freshOpenRow]);
  const openRow = freshOpenRow ?? openRowSnapshot;
  // The drawer's arrows step through this page's scenarios in on-screen order.
  const screenGroups = groupBy ? data?.groups ?? [] : [];
  const byRowId = new Map(rows.map((r) => [r.rowId, r]));
  const screenRows = screenGroups.length
    ? [...new Set(screenGroups.flatMap((g) => g.rowIds))]
        .map((id) => byRowId.get(id))
        .filter(Boolean)
    : rows;
  // The open call's run's call for each trial of its scenario, for the call drawer's picker.
  const callTrials = (openCall?.row?.trials ?? []).flatMap((trial) => {
    const task = trial.calls[openCall.run.id]?.[0];
    return task
      ? [
          {
            id: task.id,
            trialIndex: trial.trialIndex,
            status: task.status,
            task,
          },
        ]
      : [];
  });
  // Runs that asked for different trial counts say theirs on their chip;
  // otherwise the subtitle says it once.
  const trialCounts = new Set(
    runs.map((run) => run.trials).filter((n) => n != null),
  );
  const sameTrials = trialCounts.size === 1 ? [...trialCounts][0] : null;
  const gridEvals = useMemo(
    () => [
      ...(shownColumns.has("subGoalEvals") ? subGoalEvals : []),
      ...shownEvals,
    ],
    [shownColumns, subGoalEvals, shownEvals],
  );
  // The figure columns show one run's calls against the baseline's.
  const baselineRun = runs.find((run) => run.isBaseline) ?? runs[0];
  const numbersForId =
    runs.find((run) => run.id === numbersFor)?.id ??
    runs.find((run) => run !== baselineRun)?.id ??
    baselineRun?.id;
  // A server without scenario rows sends a row per trial; a scenario is its key.
  const scenarioRows = rows.some((row) => row.results);
  const onePage = data && data.totalPages <= 1;
  const scenarioKeysOf = (list) => new Set(list.map((row) => row.scenarioKey));
  let scenarioCount = null;
  if (scenarioRows) scenarioCount = data.count;
  else if (onePage) scenarioCount = scenarioKeysOf(rows).size;
  // Scenarios some run left out, countable only when every row is on this page.
  const notInEvery = onePage
    ? scenarioKeysOf(
        rows.filter((row) =>
          runs.some(
            (run) =>
              (row.results?.[run.id]?.result ??
                (row.calls[run.id]?.length ? "" : "not_run")) === "not_run",
          ),
        ),
      ).size
    : null;
  const versionOf = (key) => {
    const labels = new Set(runs.map((run) => run[key]).filter(Boolean));
    return labels.size === 1 ? [...labels][0] : null;
  };
  const openIndex = openRow
    ? screenRows.findIndex((r) => r.rowId === openRow.rowId)
    : -1;
  const totalPages = data?.totalPages ?? 1;

  if (runIds.length < MIN_COMPARE_RUNS) {
    return (
      <Box sx={{ p: 2 }}>
        <EmptyState
          icon="solar:chart-2-linear"
          title={COMPARE_COPY.tooFew}
          action={
            <Button variant="outlined" size="small" onClick={back}>
              {COMPARE_COPY.back}
            </Button>
          }
        />
      </Box>
    );
  }

  const toolbar = (
    <Stack direction="row" alignItems="center" flexWrap="wrap" gap={1.25}>
      <TraceGroupByPicker
        disabled={isPending}
        value={groupBy}
        onChange={(value) => {
          setGroupBy(value);
          setPage(1);
        }}
      />
      <CustomTooltip
        show={!isPending}
        size="small"
        arrow
        title={filterCount ? `Filter · ${filterCount}` : "Filter"}
      >
        <Button
          size="small"
          variant="outlined"
          disabled={isPending}
          onClick={(e) => setFilterAnchor(e.currentTarget)}
          startIcon={
            <Iconify
              icon="mage:filter"
              width={14}
              sx={{ color: filterCount ? "text.primary" : "text.subtitle" }}
            />
          }
          endIcon={
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={11}
              sx={{ color: "text.subtitle" }}
            />
          }
          sx={toolbarButtonSx}
        >
          <Box component="span" sx={compactHiddenSx}>
            Filter
          </Box>
          {filterCount > 0 && (
            <Box component="span" sx={{ ml: 0.5 }}>
              {`· ${filterCount}`}
            </Box>
          )}
        </Button>
      </CustomTooltip>
      <TraceColumnsPicker
        disabled={isPending}
        value={visibleColumns}
        onChange={setVisibleColumns}
        hidden={hiddenColumns}
        evals={evals}
        hiddenEvals={hiddenEvals}
        onHiddenEvalsChange={setHiddenEvals}
        columns={FIGURE_COLUMNS}
        defaults={defaultFigureColumns}
      />
    </Stack>
  );

  let body;
  if (isPending) {
    body = <CompareGridSkeleton runCount={runIds.length} />;
  } else if (failed) {
    const left = runIds.filter((id) => id !== refused?.id);
    body = refused ? (
      <EmptyState
        icon="solar:danger-triangle-linear"
        title={COMPARE_COPY.refused(refused.ordinal)}
        body={error?.message ?? COMPARE_COPY.errorBody}
        action={
          left.length >= MIN_COMPARE_RUNS ? (
            <Button
              variant="outlined"
              size="small"
              onClick={() => setRuns(left)}
            >
              {COMPARE_COPY.removeRefused(refused.ordinal)}
            </Button>
          ) : null
        }
      />
    ) : (
      <EmptyState
        icon="solar:danger-triangle-linear"
        title={COMPARE_COPY.error}
        body={COMPARE_COPY.errorBody}
      />
    );
  } else if (!rows.length) {
    body = <EmptyState icon="solar:filter-linear" title={COMPARE_COPY.empty} />;
  } else {
    body = (
      <Box
        aria-busy={isPlaceholderData}
        sx={{
          position: "relative",
          minHeight: 0,
          overflow: "auto",
          opacity: isPlaceholderData ? 0.6 : 1,
          transition: (theme) => theme.transitions.create("opacity"),
        }}
      >
        {/* A new grouping or filter is loading: the old rows stay, dimmed, under a moving line. */}
        <Fade in={isPlaceholderData} unmountOnExit>
          <LinearProgress
            aria-label={COMPARE_COPY.updating}
            sx={{ position: "sticky", top: 0, left: 0, zIndex: 4, height: 2 }}
          />
        </Fade>
        <CompareGrid
          runs={runs}
          rows={rows}
          numbersFor={numbersForId}
          baselineId={baselineRun?.id ?? null}
          // A response still loading for a new grouping has no groups yet.
          groups={groupBy && data.groups.length ? data.groups : null}
          columns={shownColumns}
          evals={gridEvals}
          showDiff={showDiff}
          matchResults={filters.scenario_result ?? null}
          onOpenRow={openRowFor}
        />
      </Box>
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      <Stack
        spacing={1.25}
        sx={{
          px: 3,
          py: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Stack direction="row" alignItems="center" spacing={2}>
          <Button
            size="small"
            variant="outlined"
            onClick={back}
            startIcon={
              <Iconify icon="solar:alt-arrow-left-linear" width={14} />
            }
          >
            {COMPARE_COPY.back}
          </Button>
          <Box minWidth={0} flex={1}>
            <Typography noWrap sx={{ typography: "m1", fontWeight: 600 }}>
              {env.name}
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.subtitle" }}
            >
              {data
                ? [
                    versionOf("environmentLabel") &&
                      COMPARE_COPY.envVersion(versionOf("environmentLabel")),
                    scenarioCount != null
                      ? COMPARE_COPY.scenarios(scenarioCount)
                      : null,
                    notInEvery ? COMPARE_COPY.notInEveryRun(notInEvery) : null,
                    sameTrials ? COMPARE_COPY.trialsEach(sameTrials) : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")
                : COMPARE_COPY.heading}
            </Typography>
          </Box>
          {toolbar}
        </Stack>
        <CompareRunPills
          runs={runs}
          showTrials={trialCounts.size > 1}
          candidates={candidates}
          // From the URL: a loading comparison still shows the previous runs.
          canRemove={runIds.length > MIN_COMPARE_RUNS}
          full={runIds.length >= MAX_COMPARE_RUNS}
          disabled={isPending}
          onRemove={(id) => setRuns(runIds.filter((r) => r !== id))}
          onAdd={(id) => setRuns([...runIds, id])}
          // The server compares every run with the first.
          onMakeBaseline={(id) => {
            // Its numbers were on show: show the old baseline's against it.
            if (id === numbersForId) setNumbersFor(baselineRun?.id ?? null);
            setRuns([id, ...runIds.filter((r) => r !== id)]);
          }}
        />
      </Stack>

      <Box ref={setScroller} sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
        <Stack spacing={2} sx={{ p: 2 }}>
          {data && isWaitingForRun(error) && (
            <Alert severity="info" data-testid="compare-waiting-for-run">
              {COMPARE_COPY.waitingForRun(
                runs.find((run) => run.id === error.execution_id)?.ordinal,
              )}
            </Alert>
          )}
          {notComparable.length > 0 && (
            <Alert severity="warning" data-testid="compare-not-comparable">
              {COMPARE_COPY.notComparable(notComparable)}
            </Alert>
          )}
          {data && <VersionChangesNotice envId={env.id} runs={runs} />}
          {data && <MustPassBanner runs={runs} />}
          <SectionCard
            sx={{
              display: "flex",
              flexDirection: "column",
              ...(cardMaxHeight && { maxHeight: cardMaxHeight }),
            }}
          >
            {data && runs.length > 0 && (
              <CompareScoreChart
                runs={runs}
                evals={chartEvals}
                evalId={chartEval}
                onEvalChange={setChartEvalId}
              />
            )}
            <CompareTableBar
              runs={runs}
              baselineRun={data ? baselineRun : null}
              changedCount={data?.changedCount ?? null}
              numbersForId={numbersForId}
              onNumbersFor={setNumbersFor}
              chips={
                <StatusFilterChips
                  value={statusChipOf(filters, chipKey)}
                  counts={statusCounts}
                  chips={scenarioStatusCounts ? SCENARIO_CHIPS : undefined}
                  onChange={(value) => {
                    setFilters((current) =>
                      withStatusChip(current, value, chipKey),
                    );
                    setPage(1);
                  }}
                />
              }
              showDiff={showDiff}
              onShowDiff={setShowDiff}
              disabled={isPending}
            />
            {body}
            {!isPending && !failed && totalPages > 1 && (
              <Stack
                direction="row"
                justifyContent="flex-end"
                sx={{
                  px: 2,
                  py: 1.5,
                  borderTop: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Pagination
                  size="small"
                  shape="rounded"
                  count={totalPages}
                  page={page}
                  onChange={(_, value) => setPage(value)}
                />
              </Stack>
            )}
          </SectionCard>
        </Stack>
      </Box>

      <FilterPanel
        anchorEl={filterAnchor}
        open={!!filterAnchor}
        onClose={() => setFilterAnchor(null)}
        filterFields={filterFields}
        currentFilters={filters}
        onApply={(result) => {
          setFilters(panelResultToFilters(result));
          setPage(1);
        }}
        showAiFilter={false}
        placement="bottom-start"
      />
      <CompareRowDrawer
        row={openRow}
        runs={runs}
        trialIndex={openTrial}
        onPickTrial={setOpenTrial}
        hasPrev={openIndex > 0}
        hasNext={openIndex >= 0 && openIndex < screenRows.length - 1}
        onPrev={() => openRowFor(screenRows[openIndex - 1])}
        onNext={() => openRowFor(screenRows[openIndex + 1])}
        onClose={() => setOpenRowSnapshot(null)}
        onOpenCall={(task, run) => {
          setOpenCall({ task, run, row: openRow });
          setOpenRowSnapshot(null);
        }}
      />
      <CallDrawer
        task={openCall?.task ?? null}
        trials={callTrials}
        onPickTrial={(id) => {
          const pick = callTrials.find((one) => one.id === id);
          if (pick) setOpenCall({ ...openCall, task: pick.task });
        }}
        executionId={openCall?.run.id ?? null}
        agentType={openCall?.run.agentType}
        onClose={() => {
          setOpenRowSnapshot(openCall?.row ?? null);
          setOpenCall(null);
        }}
      />
    </Box>
  );
}
RunCompare.propTypes = {
  env: PropTypes.shape({ id: PropTypes.string, name: PropTypes.string })
    .isRequired,
  envState: PropTypes.object,
};

// The route element: the environment comes from the workspace's Outlet.
export default function WorkspaceRunCompare() {
  const { env, envState } = useOutletContext() || {};
  if (!env) return null;
  return <RunCompare env={env} envState={envState} />;
}
