import PropTypes from "prop-types";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  Box,
  Stack,
  Button,
  Chip,
  FormControlLabel,
  IconButton,
  Pagination,
  Skeleton,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
  tableCellClasses,
  tableHeadClasses,
  tableRowClasses,
} from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import ListToolbar from "src/components/list-toolbar";
import { FilterPanel } from "src/components/filter-panel";
import { useRunCalls } from "src/api/simulate-environments/runDetail";
import {
  listMatchingCalls,
  trialCallIds,
  uniqueScenarioKeys,
} from "src/api/simulate-environments/rerunScenarios";
import { MAX_ASK_CALLS } from "src/api/simulate-environments/runAsks";

import SectionCard from "../../../../components/SectionCard";
import EmptyState from "../../../../components/EmptyState";
import EvalColumnActions from "../EvalColumnActions";
import useSelection from "../../../scenarios/useSelection";
import TraceTable from "./TraceTable";
import RerunSelectionBar from "./RerunSelectionBar";
import { TraceGroupByPicker, TraceColumnsPicker } from "./TracePickers";
import StatusFilterChips from "./StatusFilterChips";
import TraceTableSkeleton from "./TraceTableSkeleton";
import {
  buildFinishedOnlyServerFilters,
  partitionTerminalRunTrials,
  projectFinishedOnlyRunCalls,
} from "../live/useLiveToResultsHandoff";
import {
  buildTraceFilterFields,
  countFilterValues,
  panelResultToFilters,
  statusChipOf,
  toServerFilters,
  withStatusChip,
} from "./traceFilters";
import {
  CLOSED_GROUP_VIEW,
  ACTOR_GROUPING,
  GROUPINGS,
  SCENARIO_CHIPS,
  VOICE_ONLY_COLUMNS,
  GROUP_BAND_PX,
  TEXT_COL_WIDTH,
  TRACE_CELL_KEYS,
  TRACE_COLUMNS,
  TRACE_HEAD_WIDTH,
  bandCellSx,
  bodyCellSx,
  compactHiddenSx,
  defaultTraceColumns,
  headCellSx,
  isChatRun,
  numCellSx,
  pinnedLeftSx,
  toolbarButtonSx,
} from "./traceTable.constants";

const PAGE_SIZE = 50;
const bannerButtonSx = { minWidth: 0 };
// Room left under the table box for the pager row and the page's bottom gutter.
const BELOW_TABLE_PX = 88;
const PAGER_ROW_PX = 57;
const MIN_TABLE_PX = 360;

const skeletonBar = {
  bgcolor: "divider",
  "@media (prefers-reduced-motion: reduce)": {
    "&::after": { animation: "none" },
  },
};

// The real table's grid: separate borders, and the dividers the theme hides
// on a last row.
const skeletonTableSx = {
  minWidth: 1000,
  tableLayout: "auto",
  borderCollapse: "separate",
  borderSpacing: 0,
  [`& .${tableRowClasses.root}:last-of-type .${tableCellClasses.root}:not(:first-of-type)`]:
    { borderLeftColor: "divider" },
  [`& .${tableHeadClasses.root} .${tableCellClasses.root}`]: {
    borderBottomColor: "divider",
  },
};
const skeletonHeadSx = { ...headCellSx, top: GROUP_BAND_PX };
const checkboxColSx = { width: 44, minWidth: 44, px: 1, textAlign: "center" };
const TEXT_KEYS = {
  scenario: TEXT_COL_WIDTH.long,
  situation: TEXT_COL_WIDTH.long,
  subGoals: TEXT_COL_WIDTH.long,
  idealOutcome: TEXT_COL_WIDTH.long,
  conversationBranch: TEXT_COL_WIDTH.short,
};

// One line of text in `typography`, as a bar: it keeps that line's height.
function Bar({ width, typography = "s2" }) {
  return (
    <Typography component="div" sx={{ typography }}>
      <Skeleton
        variant="text"
        animation="wave"
        width={width}
        sx={skeletonBar}
      />
    </Typography>
  );
}
Bar.propTypes = {
  width: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  typography: PropTypes.string,
};

// The size of a small checkbox, whose box sits in a 24px square.
const CheckboxBar = () => (
  <Skeleton
    variant="rounded"
    animation="wave"
    width={16}
    height={16}
    sx={{ ...skeletonBar, m: "4px auto", borderRadius: "4px" }}
  />
);
const groupCellSx = { ...bodyCellSx, py: 1.25, px: 2, verticalAlign: "middle" };
const DESC_KEYS = new Set([
  "callDetails",
  ...Object.keys(TEXT_KEYS),
  "persona",
]);

// A group row's cell: the chevron, label and counts first, a count under the
// other text columns, and a figure over its aggregation under the rest.
function GroupSkeletonCell({ first, desc, width }) {
  return (
    <TableCell sx={groupCellSx}>
      {first ? (
        <Stack direction="row" alignItems="center" spacing={1.25}>
          <Skeleton
            variant="rounded"
            animation="wave"
            width={13}
            height={13}
            sx={skeletonBar}
          />
          <Bar width={width} />
          <Bar typography="s3" width={160} />
        </Stack>
      ) : desc ? (
        <Bar typography="s3" width={64} />
      ) : (
        <Stack spacing={0.25}>
          <Bar width={28} />
          <Bar typography="s3" width={24} />
        </Stack>
      )}
    </TableCell>
  );
}
GroupSkeletonCell.propTypes = {
  first: PropTypes.bool,
  desc: PropTypes.bool,
  width: PropTypes.number,
};

// One scenario row's cell for `columnKey`, laid out like TraceCell's.
function SkeletonCell({ columnKey, width }) {
  if (columnKey === "callDetails")
    return (
      <TableCell sx={{ ...bodyCellSx, pl: 5 }}>
        <Box sx={{ mb: 0.125 }}>
          <Bar width={width} />
        </Box>
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <Bar width={44} />
          <Stack direction="row" spacing={0.375}>
            {[0, 1, 2].map((dot) => (
              <Skeleton
                key={dot}
                variant="circular"
                animation="wave"
                width={7}
                height={7}
                sx={skeletonBar}
              />
            ))}
          </Stack>
          <Bar typography="s3" width={110} />
        </Stack>
        <Stack spacing={0.5} sx={{ mt: 1 }}>
          <Bar typography="s3" width={56} />
          <Bar typography="s3" width={width - 20} />
          <Bar typography="s3" width={width - 50} />
        </Stack>
      </TableCell>
    );
  if (columnKey === "persona")
    return (
      <TableCell sx={bodyCellSx}>
        <Stack spacing={0.5} sx={{ minWidth: 210 }}>
          {[150, 90, 180].map((w) => (
            <Skeleton
              key={w}
              variant="rounded"
              animation="wave"
              sx={{ ...skeletonBar, py: 0.5 }}
            >
              <Typography sx={{ typography: "s3", width: w }}>
                &nbsp;
              </Typography>
            </Skeleton>
          ))}
        </Stack>
      </TableCell>
    );
  const textWidth = TEXT_KEYS[columnKey];
  if (textWidth)
    return (
      <TableCell
        sx={{
          ...bodyCellSx,
          width: textWidth,
          minWidth: textWidth,
          maxWidth: textWidth,
        }}
      >
        <Bar width="90%" />
        <Bar width="70%" />
      </TableCell>
    );
  return (
    <TableCell sx={numCellSx}>
      <Bar width={36} />
    </TableCell>
  );
}
SkeletonCell.propTypes = {
  columnKey: PropTypes.string.isRequired,
  width: PropTypes.number,
};

// While the list loads: the real head rows over scenario rows drawn as bars,
// in the columns the table shows.
function TraceRowsSkeleton({
  columns,
  scored,
  firstColumnLabel,
  selectable,
  groups,
  evalMenus,
  isBenchmark = false,
}) {
  const keys = TRACE_CELL_KEYS.filter((key) => columns.has(key));
  // The band's segments, as the real table groups its columns.
  const band = TRACE_COLUMNS.filter((c) => keys.includes(c.key)).reduce(
    (acc, c) => {
      const last = acc[acc.length - 1];
      if (last && last.name === c.group) last.span += 1;
      else acc.push({ name: c.group, span: 1 });
      return acc;
    },
    [],
  );
  scored.forEach((e) => {
    const last = band[band.length - 1];
    if (last && last.name === e.group) last.span += 1;
    else band.push({ name: e.group, span: 1 });
  });
  return (
    <Box
      aria-busy="true"
      aria-label={isBenchmark ? "Loading tasks" : "Loading scenarios"}
      sx={{ height: "100%", overflow: "hidden" }}
    >
      <Table size="small" aria-hidden sx={skeletonTableSx}>
        <TableHead>
          <TableRow>
            {selectable && (
              <TableCell sx={{ ...bandCellSx, ...pinnedLeftSx }} />
            )}
            {band.map((segment) => (
              <TableCell
                key={segment.name}
                colSpan={segment.span}
                sx={bandCellSx}
              >
                {segment.name}
              </TableCell>
            ))}
          </TableRow>
          <TableRow>
            {selectable && (
              <TableCell sx={{ ...skeletonHeadSx, ...checkboxColSx }}>
                <CheckboxBar />
              </TableCell>
            )}
            {keys.map((key) => (
              <TableCell
                key={key}
                sx={{ ...skeletonHeadSx, width: TRACE_HEAD_WIDTH[key] }}
              >
                {key === "callDetails"
                  ? firstColumnLabel
                  : TRACE_COLUMNS.find((c) => c.key === key).label}
              </TableCell>
            ))}
            {scored.map((e) => (
              <TableCell key={e.id} sx={{ ...skeletonHeadSx, width: 150 }}>
                <Stack direction="row" alignItems="center" spacing={0.5}>
                  <Typography
                    noWrap
                    sx={{ typography: "s2", fontWeight: "fontWeightMedium" }}
                  >
                    {e.name}
                  </Typography>
                  {/* The room the eval's ⋮ menu button takes. */}
                  {evalMenus && e.group === "Evaluations" && (
                    <Box sx={{ width: 24, flexShrink: 0 }} />
                  )}
                </Stack>
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {[180, 230, 150, 210, 170, 200].map((width, i) =>
            // Grouped, a group row leads, and closed groups show only theirs.
            groups === "closed" || (groups === "open" && i === 0) ? (
              <TableRow key={width}>
                {selectable && (
                  <TableCell sx={{ ...groupCellSx, ...checkboxColSx }}>
                    <CheckboxBar />
                  </TableCell>
                )}
                {keys.map((key, k) => (
                  <GroupSkeletonCell
                    key={key}
                    first={k === 0}
                    desc={DESC_KEYS.has(key)}
                    width={width}
                  />
                ))}
                {scored.map((e) => (
                  <GroupSkeletonCell key={e.id} />
                ))}
              </TableRow>
            ) : (
              <TableRow key={width}>
                {selectable && (
                  <TableCell sx={{ ...bodyCellSx, ...checkboxColSx }}>
                    <CheckboxBar />
                  </TableCell>
                )}
                {keys.map((key) => (
                  <SkeletonCell key={key} columnKey={key} width={width} />
                ))}
                {scored.map((e) => (
                  <TableCell key={e.id} sx={numCellSx}>
                    <Bar width={48} />
                  </TableCell>
                ))}
              </TableRow>
            ),
          )}
        </TableBody>
      </Table>
    </Box>
  );
}
TraceRowsSkeleton.propTypes = {
  columns: PropTypes.instanceOf(Set).isRequired,
  // The sub-goal and eval columns, each with the band `group` it sits under.
  scored: PropTypes.array.isRequired,
  firstColumnLabel: PropTypes.string,
  selectable: PropTypes.bool,
  // "open" or "closed" while grouped, as the real table's groups are.
  groups: PropTypes.oneOf(["open", "closed"]),
  evalMenus: PropTypes.bool,
  isBenchmark: PropTypes.bool,
};

// The calls a re-run can take: only those that carry their scenario.
const tickableIds = (rows) =>
  rows.filter((t) => t.sourceScenarioKey).map((t) => t.id);

// The per-call table owns server-backed grouping, filtering, columns and paging
// for read-only execution results.
export default function RunTraceTable({
  executionId,
  onOpenCall,
  onQueryChange,
  initialFilters = {},
  activeCallId = null,
  activePage = null,
  evalActions = null,
  onRerunScenarios = null,
  onRerunInRun = null,
  onRerunEvalsInRun = null,
  runTrials = 1,
  trialsInPlan = false,
  rerunDisabledReason = null,
  onAskCalls = null,
  askDisabledReason = null,
  onLoadErrorChange,
  finishedOnly = false,
  liveTrials = null,
  finishedCount = null,
  liveViewEnabled = false,
  isBenchmark = false,
}) {
  const [groupBy, setGroupBy] = useState("goal");
  // The eval column whose ⋮ menu is open: { evalId, name, anchorEl } or null.
  const [evalMenuFor, setEvalMenuFor] = useState(null);
  const [page, setPage] = useState(1);
  const [visibleColumns, setVisibleColumns] = useState(() =>
    defaultTraceColumns(),
  );
  // The evaluations the user turned off, so one the run adds later shows.
  const [hiddenEvals, setHiddenEvals] = useState(() => new Set());
  const [filterAnchor, setFilterAnchor] = useState(null);
  // Which groups are open lives here, not in the table: a filter's loading
  // and empty states unmount the table, and its own state would go with it,
  // folding every group back up. Labels differ per axis, so each axis keeps
  // its own opened set and a change under one never touches another; Expand
  // all carries over. Calls handed over from a diagnosis issue start open: the
  // user came to see those rows, not the groups folded over them.
  const [groupState, setGroupState] = useState({
    all: !!initialFilters.callExecutionId?.length,
    expandedByAxis: {},
  });
  // Whether Expand all is still the hand-off's, so dismissing its chip may end
  // it. Once the user works the toggle, Expand all is theirs.
  const [handoffExpanded, setHandoffExpanded] = useState(
    () => !!initialFilters.callExecutionId?.length,
  );
  const groupView = useMemo(
    () => ({
      all: groupState.all,
      expanded:
        groupState.expandedByAxis[groupBy] ?? CLOSED_GROUP_VIEW.expanded,
    }),
    [groupState, groupBy],
  );
  const setGroupView = useCallback(
    (update) =>
      setGroupState((prev) => {
        const current = {
          all: prev.all,
          expanded: prev.expandedByAxis[groupBy] ?? CLOSED_GROUP_VIEW.expanded,
        };
        const next = typeof update === "function" ? update(current) : update;
        // Collapse all closes every axis, not just the one on screen.
        if (next === CLOSED_GROUP_VIEW)
          return { all: false, expandedByAxis: {} };
        return {
          all: next.all,
          expandedByAxis: { ...prev.expandedByAxis, [groupBy]: next.expanded },
        };
      }),
    [groupBy],
  );
  const expandedForRef = useRef(null);
  const [filters, setFilters] = useState(initialFilters);

  const serverFilters = useMemo(() => toServerFilters(filters), [filters]);
  const finishedCallIds = useMemo(() => {
    if (!finishedOnly) return null;
    if (finishedCount === 0) return [];
    if (!Array.isArray(liveTrials) || liveTrials.length === 0) {
      return null;
    }
    const { finishedTrials } = partitionTerminalRunTrials(liveTrials);
    if (finishedTrials.length === 0) {
      return finishedCount != null && finishedCount > 0 ? null : [];
    }
    const callIds = finishedTrials
      .map((trial) => trial.call_execution_id)
      .filter(Boolean);
    if (
      callIds.length !== finishedTrials.length ||
      (finishedCount != null && callIds.length < finishedCount) ||
      callIds.length > 100
    ) {
      return null;
    }
    return callIds;
  }, [finishedOnly, finishedCount, liveTrials]);
  const unfinishedCallIds = useMemo(() => {
    if (
      !finishedOnly ||
      !Array.isArray(liveTrials) ||
      liveTrials.length === 0
    ) {
      return [];
    }
    return partitionTerminalRunTrials(liveTrials)
      .unfinishedTrials.map((trial) => trial.call_execution_id)
      .filter(Boolean);
  }, [finishedOnly, liveTrials]);
  const {
    filters: effectiveServerFilters,
    empty: emptyFinishedScope,
    serverFinishedFiltered,
  } = useMemo(
    () =>
      finishedOnly
        ? buildFinishedOnlyServerFilters(serverFilters, finishedCallIds)
        : {
            filters: serverFilters,
            empty: false,
            serverFinishedFiltered: false,
          },
    [finishedOnly, serverFilters, finishedCallIds],
  );

  // A pager click opens the new page at its first row. Not on a drawer step:
  // there the open call's row scrolls itself into view. The table scrolls in
  // its own box, so its head and group rows can stay pinned.
  const scrollRef = useRef(null);
  const tableScrollRef = useRef(null);
  // The table box runs to the bottom of the window whatever the row count, so
  // the card never hugs a few rows. Measured, because the header above it
  // varies in height; re-measured on resize.
  const [boxHeight, setBoxHeight] = useState(null);
  const toolbarRef = useRef(null);
  const measureBox = useCallback(() => {
    const top = scrollRef.current?.getBoundingClientRect().top;
    if (top == null) return;
    setBoxHeight(
      Math.max(MIN_TABLE_PX, window.innerHeight - top - BELOW_TABLE_PX),
    );
  }, []);
  useLayoutEffect(() => {
    measureBox();
    window.addEventListener("resize", measureBox);
    return () => window.removeEventListener("resize", measureBox);
  }, [measureBox]);
  // The toolbar wraps, and its status bar grows and shrinks with the counts,
  // so its height moves the box's top without a window resize.
  useLayoutEffect(() => {
    const toolbar = toolbarRef.current;
    if (!toolbar || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(() => measureBox());
    observer.observe(toolbar);
    return () => observer.disconnect();
  }, [measureBox]);

  // Follow the drawer: when prev/next lands on a call on another page, show
  // that page. Keyed on the call too, so a manual page change doesn't stick.
  useEffect(() => {
    if (activePage) setPage(activePage);
  }, [activeCallId, activePage]);

  // Exactly what this table asks the list for. It's reported up so the call
  // drawer's prev/next read the same cache entry, in the same results order.
  const listQuery = useMemo(
    () => ({
      page,
      limit: PAGE_SIZE,
      search: "",
      filters: effectiveServerFilters,
      groupBy,
      // One row per scenario, its trials nested.
      unit: "scenario",
    }),
    [page, effectiveServerFilters, groupBy],
  );
  useEffect(() => {
    onQueryChange?.(listQuery);
  }, [listQuery, onQueryChange]);
  // Unmounting (another tab) takes the table's state with it.
  useEffect(() => () => onQueryChange?.(null), [onQueryChange]);

  const {
    tasks: rawTasks,
    columns,
    count: rawCount = 0,
    groups: rawGroups = [],
    facets = {},
    levelLabels,
    statusCounts: rawServerStatusCounts = {},
    scenarioStatusCounts: rawScenarioStatusCounts = null,
    totalPages: rawTotalPages = 1,
    agentType = null,
    runActive = false,
    isLoading: rawIsLoading,
    isFirstLoad: rawIsFirstLoad = false,
    error: rawError,
  } = useRunCalls(executionId, {
    ...listQuery,
    keepPrevious: true,
    ...(emptyFinishedScope ? { enabled: false } : {}),
    ...(liveViewEnabled ? { liveViewEnabled: true } : {}),
  });

  const projected = useMemo(() => {
    if (emptyFinishedScope) {
      return {
        tasks: [],
        groups: [],
        count: 0,
        statusCounts: {},
        scenarioStatusCounts: null,
        totalPages: 1,
      };
    }
    if (!finishedOnly) {
      return {
        tasks: rawTasks,
        groups: rawGroups,
        count: rawCount,
        statusCounts: rawServerStatusCounts,
        scenarioStatusCounts: rawScenarioStatusCounts,
        totalPages: rawTotalPages,
      };
    }
    return projectFinishedOnlyRunCalls({
      tasks: rawTasks,
      groups: rawGroups,
      count: rawCount,
      statusCounts: rawServerStatusCounts,
      scenarioStatusCounts: rawScenarioStatusCounts,
      totalPages: rawTotalPages,
      pageSize: PAGE_SIZE,
      trials: liveTrials ?? [],
      serverFinishedFiltered,
    });
  }, [
    emptyFinishedScope,
    finishedOnly,
    rawTasks,
    rawGroups,
    rawCount,
    rawServerStatusCounts,
    rawScenarioStatusCounts,
    rawTotalPages,
    liveTrials,
    serverFinishedFiltered,
  ]);

  const { tasks, groups, count, totalPages, scenarioStatusCounts } = projected;
  const serverStatusCounts = projected.statusCounts;
  const isLoading = emptyFinishedScope ? false : rawIsLoading;
  const isFirstLoad = emptyFinishedScope ? false : rawIsFirstLoad;
  const error = emptyFinishedScope ? null : rawError;

  useEffect(() => {
    if (finishedOnly && !isLoading && page > totalPages) {
      setPage(totalPages);
    }
  }, [finishedOnly, isLoading, page, totalPages]);

  // Calls ticked for a re-run. The selection survives paging: "all matching"
  // is a mode with the unticked calls as exceptions, never a list of ids.
  const selection = useSelection(count);
  const canRerun = !!onRerunScenarios;
  // Each ticked call's scenario, kept as pages load: a call ticked on another
  // page is no longer in `tasks`, but still counts toward the re-run.
  const keyByIdRef = useRef(new Map());
  // And each ticked scenario row's trials, which a re-run in this run makes
  // again together.
  const trialIdsByIdRef = useRef(new Map());
  useEffect(() => {
    tasks.forEach((t) => {
      if (t.sourceScenarioKey)
        keyByIdRef.current.set(t.id, t.sourceScenarioKey);
      const trialIds = (t.trials ?? []).map((x) => x.callId).filter(Boolean);
      if (trialIds.length) trialIdsByIdRef.current.set(t.id, trialIds);
    });
  }, [tasks]);
  // A new filter is a new set of matching calls, so the old selection no
  // longer describes it. Regrouping shows the same calls and keeps it.
  useEffect(() => {
    selection.clearRef.current();
  }, [serverFilters, selection.clearRef]);
  const pageIds = useMemo(() => tickableIds(tasks), [tasks]);
  // Whether this run has a call that can be ticked. Only the unfiltered, loaded
  // list can say: a filter matching nothing proves nothing. A run's calls are
  // all tagged or all untagged, so one page answers for the run, and the
  // answer holds while a filter is on.
  const tickable =
    isLoading || error || Object.keys(serverFilters).length
      ? null
      : pageIds.length > 0;
  // Unless a filter narrows its counts, the header reads the run from this
  // table's response on this tab, so a failed calls request is its failed
  // load too.
  useEffect(() => {
    onLoadErrorChange?.(error ?? null);
  }, [error, onLoadErrorChange]);
  useEffect(() => () => onLoadErrorChange?.(null), [onLoadErrorChange]);
  const [runTickable, setRunTickable] = useState(null);
  useEffect(() => {
    if (tickable === null) return;
    setRunTickable(tickable);
  }, [tickable]);
  const { allChecked: pageChecked, someChecked: pageIndeterminate } =
    selection.pageState(pageIds);
  const allMatching = selection.mode === "all";
  const hasSelection = canRerun && selection.count > 0;
  const tickedKeys = allMatching
    ? null
    : uniqueScenarioKeys(
        selection.idList.map((id) => ({
          sourceScenarioKey: keyByIdRef.current.get(id),
        })),
      );
  // In "all matching" the set holds exceptions, so ticking calls flips each
  // one that differs instead of adding them to the set.
  const setCalls = (ids, checked) => {
    if (!allMatching) {
      selection.setPage(ids, checked);
      return;
    }
    ids.forEach((id) => {
      if (selection.isSelected(id) !== checked) selection.toggle(id);
    });
  };
  const tableSelection =
    canRerun && runTickable !== false
      ? {
          isSelected: selection.isSelected,
          canSelect: (t) => !!t.sourceScenarioKey,
          onToggle: (t) => selection.toggle(t.id),
          onTogglePage: (checked) => setCalls(pageIds, checked),
          // A group's box covers its calls on this page, like the header's.
          groupState: (g) => {
            const ids = tickableIds(g.rows);
            const { allChecked, someChecked } = selection.pageState(ids);
            return {
              selectable: ids.length > 0,
              checked: allChecked,
              indeterminate: someChecked,
            };
          },
          // Ticks the group's calls on this page, or clears them once they are
          // all ticked.
          onToggleGroup: (g) => {
            const ids = tickableIds(g.rows);
            setCalls(ids, !ids.every((id) => selection.isSelected(id)));
          },
          pageChecked,
          pageIndeterminate,
          pageSelectable: pageIds.length > 0,
        }
      : null;
  // The calls behind the selection, with their scenarios: a re-run in this run
  // makes those calls again, a new simulation makes their scenarios again.
  const resolveSelection = async () => {
    const excludedIds =
      finishedOnly && unfinishedCallIds.length > 0
        ? [...new Set([...selection.idList, ...unfinishedCallIds])]
        : selection.idList;
    const calls = allMatching
      ? await listMatchingCalls(
          executionId,
          effectiveServerFilters,
          excludedIds,
        )
      : selection.idList
          .map((id) => ({
            id,
            sourceScenarioKey: keyByIdRef.current.get(id),
            trialIds: trialIdsByIdRef.current.get(id),
          }))
          .filter((call) => call.sourceScenarioKey);
    return {
      keys: uniqueScenarioKeys(calls),
      callIds: trialCallIds(calls),
    };
  };
  // The ticked calls' ids, for a question about them. A scenario row is every
  // trial it ran, as a re-run in this run makes them all again. "All matching"
  // reads the rows the table never loaded. Past the ask's limit it is held
  // back: before reading when the ticked rows already pass it (for "all
  // matching", the scenarios alone do: each ran at least once), after reading
  // when their trials do.
  const unitSingular = isBenchmark ? "task" : "scenario";
  const unitPlural = isBenchmark ? "tasks" : "scenarios";
  const askLimitText = (calls, what = "") =>
    `A question reads up to ${MAX_ASK_CALLS} calls; ${calls.toLocaleString()} ${what}are selected.`;
  const tickedCalls = allMatching
    ? selection.count
    : selection.idList.reduce(
        (sum, id) => sum + (trialIdsByIdRef.current.get(id)?.length || 1),
        0,
      );
  const askLimitReason =
    tickedCalls > MAX_ASK_CALLS
      ? askLimitText(tickedCalls, allMatching ? `${unitPlural} ` : "")
      : null;
  // Which selection a read is for: a read that ends after the selection
  // changed, or after the table went away, hands nothing over.
  const selectionKey = `${selection.mode}:${selection.count}:${selection.idList.join(",")}`;
  const selectionReadRef = useRef(0);
  useEffect(() => {
    selectionReadRef.current += 1;
  }, [selectionKey]);
  useEffect(
    () => () => {
      selectionReadRef.current += 1;
    },
    [],
  );
  const askCalls = async () => {
    const read = selectionReadRef.current;
    const stale = () => read !== selectionReadRef.current;
    let rows;
    try {
      rows = allMatching
        ? await listMatchingCalls(executionId, serverFilters, selection.idList)
        : selection.idList.map((id) => ({
            id,
            trialIds: trialIdsByIdRef.current.get(id),
          }));
    } catch (failure) {
      // A failed read of an earlier selection says nothing about this one.
      if (stale()) return;
      throw failure;
    }
    if (stale()) return;
    const callIds = trialCallIds(rows);
    if (callIds.length > MAX_ASK_CALLS)
      throw Object.assign(new Error("over the ask limit"), {
        askReason: askLimitText(callIds.length),
      });
    onAskCalls(callIds);
  };
  const banner = !hasSelection ? null : allMatching ? (
    <>
      <span>
        {`All ${count.toLocaleString()} matching ${unitPlural} are selected${
          selection.idList.length
            ? ` except ${selection.idList.length} you unticked`
            : ""
        }.`}
      </span>
      <Button size="small" onClick={selection.clear} sx={bannerButtonSx}>
        Clear selection
      </Button>
    </>
  ) : pageChecked && totalPages > 1 ? (
    <>
      <span>
        {pageIds.length === 1
          ? `The 1 ${unitSingular} on this page is selected.`
          : `All ${pageIds.length} ${unitPlural} on this page are selected.`}
      </span>
      <Button
        size="small"
        onClick={selection.selectAllMatching}
        sx={bannerButtonSx}
      >
        {`Select all ${count.toLocaleString()} matching ${unitPlural}`}
      </Button>
    </>
  ) : null;
  // The banner sits above the table box, so it moves the box's top.
  const bannerShown = !!banner;
  useLayoutEffect(() => {
    measureBox();
  }, [bannerShown, measureBox]);

  const chatRun = isChatRun(agentType, tasks);
  const shownColumns = useMemo(
    () =>
      chatRun
        ? new Set([...visibleColumns].filter((k) => !VOICE_ONLY_COLUMNS.has(k)))
        : visibleColumns,
    [chatRun, visibleColumns],
  );

  const anyGroupOpen = groupView.all || groupView.expanded.size > 0;
  const tableColumns = useMemo(() => {
    if (!groupBy || anyGroupOpen || !shownColumns.has("scenario"))
      return shownColumns;
    const next = new Set(shownColumns);
    next.delete("scenario");
    return next;
  }, [groupBy, anyGroupOpen, shownColumns]);

  // The eval columns to render come from the data-driven column descriptors.
  const evals = useMemo(
    () =>
      columns
        .filter((c) => c.group === "Evaluations")
        .map((c) => ({ id: c.key, name: c.label })),
    [columns],
  );
  const shownEvals = useMemo(
    () => evals.filter((e) => !hiddenEvals.has(e.id)),
    [evals, hiddenEvals],
  );
  // A query that's loading or failed has no columns; the picker keeps the last
  // evals it had, so its entries and count don't flicker on every filter.
  const lastEvalsRef = useRef(evals);
  useEffect(() => {
    if (evals.length) lastEvalsRef.current = evals;
  }, [evals]);
  const pickerEvals =
    (isLoading || error) && !evals.length ? lastEvalsRef.current : evals;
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

  // Each facet, not the object: a missing one defaults to a new object per render.
  const {
    goal: goalFacet,
    sub_goal: subGoalFacet,
    persona: personaFacet,
    age: ageFacet,
    attack: attackFacet,
    task: taskFacet,
    actor: actorFacet,
  } = facets;
  // Actor sits before Status and No grouping, as in the Filter panel's order.
  const groupings = useMemo(
    () =>
      actorFacet?.length
        ? [...GROUPINGS.slice(0, -2), ACTOR_GROUPING, ...GROUPINGS.slice(-2)]
        : GROUPINGS,
    [actorFacet],
  );
  // Counted under every filter but status, so the chips don't empty each other.
  // The table asks for scenario rows, so their chips show from the first load;
  // a server that answers with calls gets the call chips.
  const scenarioChips = !!scenarioStatusCounts || isFirstLoad;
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
          actor: actorFacet,
        },
        levelLabels,
        { scenarioResult: scenarioChips },
      ),
    [
      scenarioChips,
      goalFacet,
      subGoalFacet,
      personaFacet,
      ageFacet,
      attackFacet,
      taskFacet,
      actorFacet,
      levelLabels,
    ],
  );
  // Calls handed over from a diagnosis issue; shown as their own chip rather than
  // a Filter-panel field, since the panel cannot express an id list.
  const affectedCalls = filters.callExecutionId?.length || 0;
  const filterCount = countFilterValues(filters);
  // The panel edits its own fields; the affected-calls scope shows as its own
  // chip, so the Filter button counts only the panel's.
  const { callExecutionId, ...panelFilters } = filters;
  const panelCount = countFilterValues(panelFilters);

  const chipCounts = scenarioStatusCounts ?? serverStatusCounts;
  const chipKey = scenarioChips ? "scenario_result" : "status";
  const statusCounts = useMemo(
    () => ({
      all: Object.values(chipCounts).reduce((sum, count) => sum + count, 0),
      ...chipCounts,
    }),
    [chipCounts],
  );
  // The chips and the panel's Status or Scenario result field edit the same
  // filter; a chip lights up only when it alone describes it.
  const statusChip = statusChipOf(filters, chipKey);

  // A call link's scope isn't a panel field: keep it.
  const keepScope = (next) => ({
    ...next,
    ...(callExecutionId && { callExecutionId }),
  });
  const applyFilters = (result) =>
    setFilters(keepScope(panelResultToFilters(result)));
  // Leaving the affected calls: the groups of those calls the user saw stay
  // open; the rest of the run comes back closed, unless the user turned Expand
  // all on.
  const endHandoff = () => {
    if (handoffExpanded) setGroupState((prev) => ({ ...prev, all: false }));
    setHandoffExpanded(false);
  };
  const clearFilters = () => {
    setFilters({});
    endHandoff();
    setPage(1);
  };

  // Like a "select all" box: on only while every group on screen is open,
  // however they were opened.
  const allOpen =
    groups.length > 0 &&
    groups.every((g) => groupView.all || groupView.expanded.has(g.label));

  const title = (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      spacing={1.25}
      useFlexGap
    >
      <TraceGroupByPicker
        value={groupBy}
        options={groupings}
        onChange={(value) => {
          setGroupBy(value);
          // The open call's group has to open again under the new axis.
          expandedForRef.current = null;
          setPage(1);
        }}
      />
      {groupBy && (
        <FormControlLabel
          control={
            <Switch
              size="small"
              checked={allOpen}
              onChange={() => {
                setHandoffExpanded(false);
                setGroupView((prev) =>
                  allOpen
                    ? CLOSED_GROUP_VIEW
                    : {
                        all: true,
                        expanded: new Set([
                          ...prev.expanded,
                          ...groups.map((g) => g.label),
                        ]),
                      },
                );
              }}
            />
          }
          label="Expand all"
          sx={{
            ml: 0.5,
            mr: 0,
            flexShrink: 0,
            ".MuiFormControlLabel-label": {
              typography: "s2",
              whiteSpace: "nowrap",
            },
          }}
        />
      )}
      <CustomTooltip
        show
        size="small"
        arrow
        title={panelCount > 0 ? `Filter · ${panelCount}` : "Filter"}
      >
        <Button
          size="small"
          variant="outlined"
          onClick={(e) => setFilterAnchor(e.currentTarget)}
          startIcon={
            <Iconify
              icon="mage:filter"
              width={14}
              sx={{ color: panelCount ? "text.primary" : "text.subtitle" }}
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
          {panelCount > 0 && (
            <>
              <Box
                component="span"
                sx={{
                  mx: 0.5,
                  color: "text.subtitle",
                  fontWeight: "fontWeightRegular",
                  ...compactHiddenSx,
                }}
              >
                ·
              </Box>
              <Box component="span" sx={{ color: "text.primary" }}>
                {panelCount}
              </Box>
            </>
          )}
        </Button>
      </CustomTooltip>
      {affectedCalls > 0 && (
        <Chip
          size="small"
          label={`${affectedCalls} affected call${affectedCalls === 1 ? "" : "s"}`}
          onDelete={() => {
            setFilters(({ callExecutionId: _ids, ...rest }) => rest);
            endHandoff();
            setPage(1);
          }}
        />
      )}
    </Stack>
  );

  const action = (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      spacing={1.5}
      useFlexGap
      sx={{ ml: "auto" }}
    >
      {/* Before the first response there are no counts and no eval columns:
          every status at 0 and the base column count would swap for the
          run's own a moment later, so both hold a placeholder. */}
      {isFirstLoad ? (
        <>
          <Skeleton variant="rounded" width={140} height={28} />
          <Skeleton variant="rounded" width={120} height={28} />
        </>
      ) : (
        <>
          <StatusFilterChips
            value={statusChip}
            counts={statusCounts}
            chips={scenarioChips ? SCENARIO_CHIPS : undefined}
            onChange={(value) => {
              setFilters((current) => withStatusChip(current, value, chipKey));
              setPage(1);
            }}
          />
          <TraceColumnsPicker
            value={visibleColumns}
            onChange={setVisibleColumns}
            hidden={chatRun ? VOICE_ONLY_COLUMNS : undefined}
            evals={pickerEvals}
            hiddenEvals={hiddenEvals}
            onHiddenEvalsChange={setHiddenEvals}
          />
        </>
      )}
      {hasSelection && (
        <RerunSelectionBar
          selectedCalls={selection.count}
          scenarioCount={tickedKeys ? tickedKeys.length : null}
          allMatching={allMatching}
          runTrials={runTrials}
          trialsInPlan={trialsInPlan}
          disabledReason={rerunDisabledReason}
          resolveSelection={resolveSelection}
          // A new simulation keeps the selection until the new run opens (the
          // run page starts fresh there), so a refused start leaves the ticks
          // in place to try again. A re-run in this run clears it once queued.
          onRerun={onRerunScenarios}
          onRerunInRun={
            onRerunInRun
              ? (callIds) =>
                  onRerunInRun(callIds, { onSuccess: selection.clear })
              : null
          }
          // Re-grading also stays on this run, so it clears the ticks once
          // queued too; a refusal leaves them in place to try again.
          onRerunEvalsInRun={
            onRerunEvalsInRun
              ? (callIds) =>
                  onRerunEvalsInRun(callIds, { onSuccess: selection.clear })
              : null
          }
          onAsk={onAskCalls ? askCalls : null}
          askDisabledReason={askDisabledReason || askLimitReason}
          selectionKey={selectionKey}
          onClear={selection.clear}
        />
      )}
    </Stack>
  );
  const showPager = !isLoading && count > 0 && totalPages > 1;
  const rangeStart = count ? (page - 1) * PAGE_SIZE + 1 : 0;
  const rangeEnd = Math.min(page * PAGE_SIZE, count);

  return (
    <>
      {/* The toolbar sits above the table card, as on the other list pages;
          the card holds only the table and its pager. The wrapper is the
          container the toolbar's compact layout measures. */}
      <Box sx={{ containerType: "inline-size" }}>
        <Box ref={toolbarRef}>
          <ListToolbar
            flexWrap="wrap"
            useFlexGap
            justifyContent="space-between"
            // The run's tabs above already leave a gap; no top padding on top of it.
            sx={{ columnGap: 2, rowGap: 1.25, pt: 0 }}
          >
            {title}
            {action}
          </ListToolbar>
        </Box>
        <SectionCard>
          {banner && (
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="center"
              flexWrap="wrap"
              gap={1}
              sx={{
                px: 2,
                py: 0.75,
                typography: "s3",
                color: "text.subtitle",
                bgcolor: "background.neutral",
                borderTop: "1px solid",
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              {banner}
            </Stack>
          )}
          {/* A fixed-height box, like the Scenarios tab: the card keeps its size
            whatever the row count, and the pager below never moves. The table
            scrolls inside it, in its own box. */}
          <Box
            ref={scrollRef}
            sx={{
              // Without a pager, the box takes the pager's room too.
              height:
                boxHeight == null
                  ? "calc(100dvh - 400px)"
                  : boxHeight + (showPager ? 0 : PAGER_ROW_PX),
              overflowY: "auto",
            }}
          >
            {isFirstLoad ? (
              <TraceTableSkeleton />
            ) : isLoading ? (
              <TraceRowsSkeleton
                columns={tableColumns}
                scored={[
                  ...(shownColumns.has("subGoalEvals")
                    ? subGoalEvals.map((e) => ({
                        ...e,
                        group: "Sub-goal Results",
                      }))
                    : []),
                  ...shownEvals.map((e) => ({ ...e, group: "Evaluations" })),
                ]}
                firstColumnLabel={
                  (groupBy && groupings.find((g) => g.id === groupBy)?.label) ||
                  "Run details"
                }
                selectable={!!tableSelection}
                evalMenus={!!evalActions}
                isBenchmark={isBenchmark}
                groups={
                  !groupBy
                    ? undefined
                    : groupView.all || groupView.expanded.size
                      ? "open"
                      : "closed"
                }
              />
            ) : error ? (
              <EmptyState
                icon="solar:danger-triangle-linear"
                title="Couldn't load calls"
                body="Something went wrong loading this run's calls. Try again."
              />
            ) : tasks.length === 0 ? (
              <EmptyState
                icon="solar:filter-linear"
                title={
                  isBenchmark
                    ? "No tasks match that filter"
                    : "No scenarios match that filter"
                }
                action={
                  filterCount > 0 && (
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={clearFilters}
                    >
                      Clear filter
                    </Button>
                  )
                }
              />
            ) : (
              <TraceTable
                key={groupBy}
                columns={tableColumns}
                groups={groups}
                rows={groupBy ? null : tasks}
                evals={shownEvals}
                subGoalEvals={subGoalEvals}
                groupView={groupView}
                onGroupViewChange={setGroupView}
                expandedForRef={expandedForRef}
                firstColumnLabel={
                  groupBy
                    ? groupings.find((g) => g.id === groupBy)?.label
                    : undefined
                }
                onOpen={onOpenCall}
                activeCallId={activeCallId}
                scrollRef={tableScrollRef}
                runActive={runActive}
                chatRun={chatRun}
                isBenchmark={isBenchmark}
                renderEvalHeaderAction={
                  evalActions
                    ? (e) => (
                        <IconButton
                          size="small"
                          aria-label={`Actions for ${e.name}`}
                          onClick={(event) =>
                            setEvalMenuFor({
                              evalId: e.id,
                              name: e.name,
                              anchorEl: event.currentTarget,
                            })
                          }
                        >
                          <Iconify
                            icon="solar:menu-dots-vertical-linear"
                            width={14}
                            sx={{ color: "text.subtitle" }}
                          />
                        </IconButton>
                      )
                    : null
                }
                selection={tableSelection}
              />
            )}
          </Box>
          {showPager && (
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              flexWrap="wrap"
              gap={1}
              sx={{
                px: 2,
                py: 1.5,
                borderTop: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.subtitle",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                Showing {rangeStart.toLocaleString()}–
                {rangeEnd.toLocaleString()} of {count.toLocaleString()}
              </Typography>
              <Pagination
                size="small"
                shape="rounded"
                count={totalPages}
                page={page}
                onChange={(_, value) => {
                  setPage(value);
                  tableScrollRef.current?.scrollTo?.({ top: 0 });
                }}
                siblingCount={1}
                boundaryCount={1}
              />
            </Stack>
          )}
        </SectionCard>
      </Box>

      <FilterPanel
        anchorEl={filterAnchor}
        open={!!filterAnchor}
        onClose={() => setFilterAnchor(null)}
        filterFields={filterFields}
        currentFilters={panelFilters}
        onApply={(result) => {
          applyFilters(result);
          setPage(1);
        }}
        // The AI box isn't wired for run calls; Basic/Query cover the filters.
        showAiFilter={false}
        placement="bottom-start"
      />

      {evalActions && (
        <EvalColumnActions
          {...evalActions}
          menuFor={evalMenuFor}
          onClose={() => setEvalMenuFor(null)}
        />
      )}
    </>
  );
}
RunTraceTable.propTypes = {
  executionId: PropTypes.string,
  onOpenCall: PropTypes.func,
  onQueryChange: PropTypes.func,
  initialFilters: PropTypes.object,
  activeCallId: PropTypes.string,
  activePage: PropTypes.number,
  // Given, each eval column header gets a ⋮ menu to re-run or edit that eval.
  // The run page answers `onRerun(configs)` and `onEdit(config)` with its one
  // edit form and confirm dialog; `rerunPending` is that page's re-run.
  evalActions: PropTypes.shape({
    runTestId: PropTypes.string,
    canRun: PropTypes.bool,
    grading: PropTypes.bool,
    rerunPending: PropTypes.bool,
    onRerun: PropTypes.func,
    onEdit: PropTypes.func,
  }),
  // Given, calls can be ticked and re-run as a new simulation: called with the
  // scenario keys and the trials picked.
  onRerunScenarios: PropTypes.func,
  // Given, ticked calls can also be re-run inside this run: called with the
  // call ids and `{ onSuccess }`.
  onRerunInRun: PropTypes.func,
  // Given, ticked calls can be graded again inside this run, with no new
  // calls: called with the call ids and `{ onSuccess }`.
  onRerunEvalsInRun: PropTypes.func,
  runTrials: PropTypes.number,
  // A new simulation opens the run plan, which sets its trials.
  trialsInPlan: PropTypes.bool,
  rerunDisabledReason: PropTypes.string,
  // Given, ticked calls can be asked about: called with their ids.
  onAskCalls: PropTypes.func,
  askDisabledReason: PropTypes.string,
  // Told the calls request's error, or null once it loads or the table unmounts.
  onLoadErrorChange: PropTypes.func,
  finishedOnly: PropTypes.bool,
  liveTrials: PropTypes.arrayOf(PropTypes.object),
  finishedCount: PropTypes.number,
  liveViewEnabled: PropTypes.bool,
  isBenchmark: PropTypes.bool,
};
