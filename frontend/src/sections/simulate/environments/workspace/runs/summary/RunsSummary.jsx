import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Stack,
  Typography,
  Button,
  Popover,
  TextField,
  MenuItem,
  Checkbox,
  ListItemText,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { ObjectFilterPanel } from "src/components/filter";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import {
  RUNS_PAGE_SIZE,
  useRunFilterIndex,
} from "src/api/simulate-environments/runs";
import { MAX_COMPARE_RUNS } from "src/api/simulate-environments/compareRuns";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import SectionCard from "../../../components/SectionCard";
import EmptyState from "../../../components/EmptyState";
import { useRunsSummary } from "./useRunsSummary";
import SummaryGraph from "./SummaryGraph";
import SummaryLegend from "./SummaryLegend";
import SummaryTable from "./SummaryTable";
import { dataColor } from "../runs.constants";
import {
  buildRunFilterFields,
  countCoveredScenarios,
  countRunFilters,
  isFinishedBaselineCandidate,
  matchesRunFilters,
  normalizeRunFilters,
} from "./summaryData";
import { COMPARE_COPY } from "../../workspace.constants";
import { LoadingScreen } from "src/components/loading-screen";
import ErrorState from "src/components/error-state";
import { MIN_COMPARE_RUNS } from "../compare/compare.constants";

// The Runs tab: every run of the environment as one summary — the eval-score
// trend graph over the runs table. Two to eight finished runs can be ticked
// and compared on their own page. Choosing a winner is a later phase,
// surfaced as "coming soon" so the shell matches the design without faking the
// behaviour.
// Title, legend, graph and the runs bar (~440px) plus ~320px of table rows.
const MIN_SUMMARY_PX = 760;
// How many eval lines the graph draws before the user picks their own.
const DEFAULT_SHOWN_EVALS = 5;
const GRAPH_RUN_OPTIONS = [1, 2, 3, 4, 5];
const DEFAULT_GRAPH_RUNS = 1;

export default function RunsSummary({
  env,
  envState,
  scenarioCount: scenarioCountProp,
  onOpenRun,
  onGo,
}) {
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(RUNS_PAGE_SIZE);
  const [graphRuns, setGraphRuns] = useState(DEFAULT_GRAPH_RUNS);
  // The selected rows themselves, so a selection survives paging.
  const [selected, setSelected] = useState([]);
  const [filters, setFilters] = useState({});
  const [filterAnchor, setFilterAnchor] = useState(null);
  const [baselineState, setBaselineState] = useState(null);
  const navigate = useNavigate();
  const { allowed: liveViewEnabled } = useFeatureAllowed(
    CAPABILITY.SIMULATE_LIVE_VIEW,
  );
  const filterCount = countRunFilters(filters);
  const filterIndex = useRunFilterIndex(env, envState);
  const matchedIds = useMemo(
    () =>
      filterCount
        ? filterIndex.runs
            .filter((r) => matchesRunFilters(r, filters))
            .map((r) => r.id)
        : undefined,
    [filterIndex.runs, filters, filterCount],
  );
  const matchedMaxPage = matchedIds
    ? Math.max(0, Math.ceil(matchedIds.length / pageSize) - 1)
    : null;
  const effectivePage =
    matchedMaxPage != null ? Math.min(page, matchedMaxPage) : page;
  const selectedIds = selected.map((r) => r.executionId);
  const canSelect = (row) =>
    selected.length < MAX_COMPARE_RUNS &&
    !!row.executionId &&
    row.runState === "finished";
  const toggleSelect = (row) =>
    setSelected((prev) =>
      prev.some((r) => r.executionId === row.executionId)
        ? prev.filter((r) => r.executionId !== row.executionId)
        : [...prev, row],
    );
  const {
    rows,
    rowsChrono,
    evals,
    series,
    count,
    coveredScenarioCount,
    isLoading,
    error,
    refetch,
  } = useRunsSummary(
    env,
    envState,
    { page: effectivePage, pageSize, ids: matchedIds },
    graphRuns,
  );
  const maxPage =
    count != null ? Math.max(0, Math.ceil(count / pageSize) - 1) : null;
  const activePage =
    maxPage != null ? Math.min(effectivePage, maxPage) : effectivePage;
  useEffect(() => {
    if (maxPage != null && page > maxPage) {
      setPage(maxPage);
    }
  }, [page, maxPage]);
  // A ticked run on this page reads its latest state: one no longer finished
  // (re-graded, say) can't be compared or kept as an active baseline.
  const pickedBaseline =
    baselineState?.envId === env?.id ? baselineState.row : null;
  const baseline = pickedBaseline
    ? rows.find((r) => r.id === pickedBaseline.id) ?? pickedBaseline
    : null;
  const activeBaseline = isFinishedBaselineCandidate(baseline)
    ? baseline
    : null;

  const live = selected.map(
    (s) => rows.find((r) => r.executionId === s.executionId) ?? s,
  );
  const comparable =
    live.length >= MIN_COMPARE_RUNS &&
    live.every((r) => r.runState === "finished");
  const canSetBaseline =
    live.length === 1 &&
    isFinishedBaselineCandidate(live[0]) &&
    live[0].id !== activeBaseline?.id;
  const setAsBaseline = () => {
    if (!canSetBaseline) return;
    setBaselineState({ envId: env?.id, row: live[0] });
    setSelected([]);
  };
  const removeBaseline = () => setBaselineState(null);
  // The picked baseline (if among the selected runs) or the first run picked is
  // the baseline the others are compared with.
  const compare = () => {
    const ids = live.map((r) => r.executionId);
    const ordered =
      activeBaseline?.executionId && ids.includes(activeBaseline.executionId)
        ? [
            activeBaseline.executionId,
            ...ids.filter((id) => id !== activeBaseline.executionId),
          ]
        : ids;
    navigate(paths.dashboard.simulate.environments.compare(env.id, ordered));
  };

  const filterFields = useMemo(
    () => buildRunFilterFields(filterIndex.runs, filters),
    [filterIndex.runs, filters],
  );
  const applyFilters = (result) => {
    const next = normalizeRunFilters(result);
    setFilters(next);
    setPage(0);
    setSelected((prev) => prev.filter((r) => matchesRunFilters(r, next)));
  };
  // The server counts over every run of the environment; the page-local
  // fallback only serves mock runs and environments with no run-test.
  const scenarioCount =
    coveredScenarioCount ??
    countCoveredScenarios(
      rows,
      scenarioCountProp ?? envState.scenarios?.length ?? 0,
    );

  // Which eval lines to draw. Until the user picks, the first five; the last
  // one cannot be unticked (an empty chart reads as a bug, not a choice).
  const [pickedIds, setPickedIds] = useState(null);
  const [highlightedId, setHighlightedId] = useState(null);
  const shown = pickedIds
    ? evals.filter((e) => pickedIds.includes(e.id))
    : evals.slice(0, DEFAULT_SHOWN_EVALS);
  const shownSeries = series.filter((s) => shown.some((e) => e.id === s.id));
  const categories = rowsChrono.map((r, i) =>
    i === rowsChrono.length - 1 ? `${r.label} · latest` : r.label,
  );

  const toggleEval = (ids) => {
    // ids = the currently-checked set from the multi-select.
    if (!ids.length) return; // keep at least one line
    setPickedIds(ids);
  };

  // A deep link to ?tab=runs keeps the tab while the runs load; show that
  // they are loading rather than an empty summary.
  if (error && rows.length === 0) {
    return (
      <ErrorState title="Couldn't load run history" onRetry={() => refetch()} />
    );
  }
  if (isLoading && rows.length === 0) {
    return <LoadingScreen compact />;
  }

  const preparingOnly =
    rows.length > 0 && rows.every((row) => row.adaptationJobId);

  return (
    // The tab's height: the header, legend and graph keep their size and the
    // runs table takes the rest, scrolling on its own, so the graph stays in
    // view however many runs there are. On a short panel it stops shrinking at
    // room for the graph plus a few table rows, and the panel scrolls instead.
    <Box
      sx={{
        p: 2,
        height: preparingOnly ? "auto" : `max(100%, ${MIN_SUMMARY_PX}px)`,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {/* The graph's tooltip grows down past the chart; a clipping card
          would cut it off. */}
      <SectionCard
        sx={{
          overflow: "visible",
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        {!preparingOnly && (
          <>
            {/* eval filter + legend */}
            <Stack
              direction="row"
              alignItems="center"
              spacing={2}
              sx={{ px: 2.5, pt: 1.5, pb: 0.5, flexShrink: 0 }}
            >
              <TextField
                select
                size="small"
                value={graphRuns}
                onChange={(e) => setGraphRuns(Number(e.target.value))}
                inputProps={{ "aria-label": "Runs in graph" }}
                sx={{ width: 150, flexShrink: 0 }}
              >
                {GRAPH_RUN_OPTIONS.map((n) => (
                  <MenuItem key={n} value={n}>
                    Latest {n} {n === 1 ? "run" : "runs"}
                  </MenuItem>
                ))}
              </TextField>
              {evals.length > 0 && (
                <TextField
                  select
                  size="small"
                  value={shown.map((e) => e.id)}
                  onChange={(e) => toggleEval(e.target.value)}
                  SelectProps={{
                    multiple: true,
                    renderValue: (ids) =>
                      ids.length === evals.length
                        ? `All ${evals.length} evals`
                        : `${ids.length} of ${evals.length} evals`,
                  }}
                  sx={{ width: 200, flexShrink: 0 }}
                >
                  {evals.map((e) => {
                    const on = shown.some((x) => x.id === e.id);
                    return (
                      <MenuItem key={e.id} value={e.id}>
                        <Checkbox
                          size="small"
                          checked={on}
                          disabled={on && shown.length === 1}
                          sx={{ p: 0.5, mr: 0.75 }}
                        />
                        <Box
                          sx={{
                            width: 8,
                            height: 8,
                            borderRadius: "50%",
                            bgcolor: (t) => dataColor(t, e.colorIndex),
                            mr: 1,
                            flexShrink: 0,
                          }}
                        />
                        <ListItemText primary={e.name} />
                      </MenuItem>
                    );
                  })}
                </TextField>
              )}
              <SummaryLegend evals={shown} onHighlight={setHighlightedId} />
            </Stack>

            <SummaryGraph
              categories={categories}
              series={shownSeries}
              highlightedId={highlightedId}
            />
          </>
        )}

        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1,
            borderTop: preparingOnly ? 0 : "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            sx={{
              typography: "s1",
              fontWeight: 500,
              whiteSpace: "nowrap",
              flexShrink: 0,
            }}
          >
            Runs (
            {filterCount
              ? `${count ?? 0} of ${filterIndex.count ?? count ?? 0}`
              : count}
            )
          </Typography>
          {preparingOnly ? (
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {rows.some((row) => row.canCancel || row.runState === "booting")
                ? "Your run starts automatically after adaptation. You can leave this page."
                : "No scenarios have started. Open the adaptation for details."}
            </Typography>
          ) : (
            <>
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  flexShrink: 0,
                }}
              >
                across {scenarioCount}{" "}
                {scenarioCount === 1 ? "scenario" : "scenarios"}
              </Typography>
              <Typography
                aria-hidden="true"
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  flexShrink: 0,
                }}
              >
                ·
              </Typography>
              <Typography
                noWrap
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  flex: 1,
                  minWidth: 0,
                }}
              >
                {activeBaseline
                  ? `changes vs ${activeBaseline.label} (baseline)`
                  : "changes vs the first run on each version"}
              </Typography>
              <OverflowTooltip
                title={
                  selected.length
                    ? COMPARE_COPY.picked(selected.length)
                    : COMPARE_COPY.pick
                }
              >
                <Typography
                  noWrap
                  sx={{
                    typography: "s2",
                    color: "text.secondary",
                    minWidth: 0,
                  }}
                >
                  {selected.length
                    ? COMPARE_COPY.picked(selected.length)
                    : COMPARE_COPY.pick}
                </Typography>
              </OverflowTooltip>
              {selected.length > 0 && (
                <Button
                  size="small"
                  onClick={() => setSelected([])}
                  sx={{ flexShrink: 0 }}
                >
                  {COMPARE_COPY.clear}
                </Button>
              )}
              {canSetBaseline && (
                <Button
                  variant="outlined"
                  size="small"
                  onClick={setAsBaseline}
                  startIcon={
                    <Iconify icon="solar:transfer-vertical-linear" width={15} />
                  }
                  sx={{ flexShrink: 0 }}
                >
                  Set as baseline
                </Button>
              )}
              {baseline && (
                <Button
                  variant="outlined"
                  size="small"
                  onClick={removeBaseline}
                  startIcon={<Iconify icon="solar:close-linear" width={14} />}
                  sx={{ flexShrink: 0 }}
                >
                  Remove baseline
                </Button>
              )}
              <Button
                variant="outlined"
                size="small"
                disabled={!comparable}
                onClick={compare}
                sx={{ flexShrink: 0 }}
              >
                {COMPARE_COPY.compare}
              </Button>
              <Box
                sx={{
                  width: "1px",
                  height: 20,
                  bgcolor: "divider",
                  mx: "4px !important",
                  flexShrink: 0,
                }}
              />
              <Button
                variant={filterCount > 0 ? "contained" : "outlined"}
                color={filterCount > 0 ? "primary" : undefined}
                size="small"
                onClick={(e) => setFilterAnchor(e.currentTarget)}
                startIcon={<Iconify icon="solar:filter-linear" width={15} />}
                sx={{ flexShrink: 0 }}
              >
                Filter{filterCount ? ` (${filterCount})` : ""}
              </Button>
              {filterIndex.error && filterIndex.runs.length === 0 ? (
                <Popover
                  open={Boolean(filterAnchor)}
                  anchorEl={filterAnchor}
                  onClose={() => setFilterAnchor(null)}
                  anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                  transformOrigin={{ vertical: "top", horizontal: "right" }}
                  slotProps={{
                    paper: {
                      sx: {
                        mt: 0.5,
                        p: 1.5,
                        border: "1px solid",
                        borderColor: "divider",
                        borderRadius: 1,
                      },
                    },
                  }}
                >
                  <Stack direction="row" alignItems="center" spacing={1.5}>
                    <Typography
                      sx={{ typography: "s2", color: "text.secondary" }}
                    >
                      Couldn&apos;t load filters.
                    </Typography>
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={() => filterIndex.refetch?.()}
                    >
                      Retry
                    </Button>
                  </Stack>
                </Popover>
              ) : (
                <ObjectFilterPanel
                  anchorEl={filterAnchor}
                  open={Boolean(filterAnchor)}
                  onClose={() => setFilterAnchor(null)}
                  filterFields={filterFields}
                  currentFilters={filters}
                  onApply={applyFilters}
                  basicOnly
                  placement="bottom-end"
                />
              )}
              <Button
                variant="outlined"
                size="small"
                onClick={() => onGo?.("evals")}
                startIcon={
                  <Iconify icon="solar:add-circle-linear" width={15} />
                }
                sx={{ flexShrink: 0 }}
              >
                Add evals
              </Button>
              <CustomTooltip
                show
                arrow
                size="small"
                title="Choosing a winner is coming soon"
              >
                <span>
                  <Button
                    variant="outlined"
                    size="small"
                    disabled
                    startIcon={
                      <Iconify icon="solar:cup-star-linear" width={15} />
                    }
                  >
                    Choose winner
                  </Button>
                </span>
              </CustomTooltip>
            </>
          )}
        </Stack>

        {filterCount > 0 && !isLoading && count === 0 ? (
          <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
            <EmptyState
              icon="solar:filter-linear"
              title="No runs match these filters"
              action={
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => applyFilters({})}
                >
                  Clear filters
                </Button>
              }
            />
          </Box>
        ) : (
          <SummaryTable
            rows={rows}
            baselineRun={activeBaseline}
            evals={evals}
            onOpenRun={onOpenRun}
            selectedIds={selectedIds}
            canSelect={canSelect}
            onToggleSelect={preparingOnly ? undefined : toggleSelect}
            liveViewEnabled={liveViewEnabled}
          />
        )}
        {count > RUNS_PAGE_SIZE && (
          <Box
            sx={{
              flexShrink: 0,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <DataTablePagination
              page={activePage}
              pageSize={pageSize}
              total={count}
              onPageChange={setPage}
              onPageSizeChange={(n) => {
                setPageSize(n);
                setPage(0);
              }}
            />
          </Box>
        )}
      </SectionCard>
    </Box>
  );
}

RunsSummary.propTypes = {
  env: PropTypes.shape({ id: PropTypes.string, name: PropTypes.string })
    .isRequired,
  envState: PropTypes.shape({ scenarios: PropTypes.array }).isRequired,
  scenarioCount: PropTypes.number,
  onOpenRun: PropTypes.func,
  onGo: PropTypes.func,
};
