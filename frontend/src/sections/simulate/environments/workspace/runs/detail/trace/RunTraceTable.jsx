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
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import ListToolbar from "src/components/list-toolbar";
import { FilterPanel } from "src/components/filter-panel";
import { useRunCalls } from "src/api/simulate-environments/runDetail";
import {
  listMatchingCalls,
  uniqueScenarioKeys,
} from "src/api/simulate-environments/rerunScenarios";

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
  GROUPINGS,
  VOICE_ONLY_COLUMNS,
  compactHiddenSx,
  defaultTraceColumns,
  isChatRun,
  toolbarButtonSx,
} from "./traceTable.constants";

const PAGE_SIZE = 50;
const bannerButtonSx = { minWidth: 0 };
// Room left under the table box for the pager row and the page's bottom gutter.
const BELOW_TABLE_PX = 88;
const PAGER_ROW_PX = 57;
const MIN_TABLE_PX = 360;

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
  runTrials = 1,
  trialsInPlan = false,
  rerunDisabledReason = null,
  onTickableChange,
  onLoadErrorChange,
  finishedOnly = false,
  liveTrials = null,
  finishedCount = null,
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
  });

  const projected = useMemo(() => {
    if (emptyFinishedScope) {
      return {
        tasks: [],
        groups: [],
        count: 0,
        statusCounts: {},
        totalPages: 1,
      };
    }
    if (!finishedOnly) {
      return {
        tasks: rawTasks,
        groups: rawGroups,
        count: rawCount,
        statusCounts: rawServerStatusCounts,
        totalPages: rawTotalPages,
      };
    }
    return projectFinishedOnlyRunCalls({
      tasks: rawTasks,
      groups: rawGroups,
      count: rawCount,
      statusCounts: rawServerStatusCounts,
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
    rawTotalPages,
    liveTrials,
    serverFinishedFiltered,
  ]);

  const { tasks, groups, count, totalPages } = projected;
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
  useEffect(() => {
    tasks.forEach((t) => {
      if (t.sourceScenarioKey)
        keyByIdRef.current.set(t.id, t.sourceScenarioKey);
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
  // The header reads the run from this table's response on this tab, so a
  // failed calls request is its failed load too.
  useEffect(() => {
    onLoadErrorChange?.(error ?? null);
  }, [error, onLoadErrorChange]);
  useEffect(() => () => onLoadErrorChange?.(null), [onLoadErrorChange]);
  const [runTickable, setRunTickable] = useState(null);
  useEffect(() => {
    if (tickable === null) return;
    setRunTickable(tickable);
    onTickableChange?.(tickable);
  }, [tickable, onTickableChange]);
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
          .map((id) => ({ id, sourceScenarioKey: keyByIdRef.current.get(id) }))
          .filter((call) => call.sourceScenarioKey);
    return {
      keys: uniqueScenarioKeys(calls),
      callIds: calls.map((call) => call.id),
    };
  };
  const banner = !hasSelection ? null : allMatching ? (
    <>
      <span>
        {`All ${count.toLocaleString()} matching calls are selected${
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
          ? "The 1 call on this page is selected."
          : `All ${pageIds.length} calls on this page are selected.`}
      </span>
      <Button
        size="small"
        onClick={selection.selectAllMatching}
        sx={bannerButtonSx}
      >
        {`Select all ${count.toLocaleString()} matching calls`}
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
        .map((c) => ({ id: c.key, name: c.label })),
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
      ),
    [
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

  // Counted under every filter but status, so the chips don't empty each other.
  const statusCounts = useMemo(
    () => ({
      all: Object.values(serverStatusCounts).reduce(
        (sum, count) => sum + count,
        0,
      ),
      ...serverStatusCounts,
    }),
    [serverStatusCounts],
  );
  // The chips and the panel's Status field edit the same filter; a chip lights
  // up only when it alone describes it.
  const statusChip = statusChipOf(filters);

  // The panel edits its own fields; the affected-calls scope stays until its chip
  // is dismissed.
  const { callExecutionId, ...panelFilters } = filters;
  const keepScope = (next) =>
    callExecutionId ? { ...next, callExecutionId } : next;
  const applyFilters = (result) =>
    setFilters(keepScope(panelResultToFilters(result)));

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
        title={
          filterCount - affectedCalls > 0
            ? `Filter · ${filterCount - affectedCalls}`
            : "Filter"
        }
      >
        <Button
          size="small"
          variant="outlined"
          onClick={(e) => setFilterAnchor(e.currentTarget)}
          startIcon={
            <Iconify
              icon="mage:filter"
              width={15}
              sx={{ color: filterCount ? "text.primary" : "text.subtitle" }}
            />
          }
          endIcon={
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={12}
              sx={{ color: "text.subtitle" }}
            />
          }
          sx={toolbarButtonSx}
        >
          <Box component="span" sx={compactHiddenSx}>
            Filter
          </Box>
          {filterCount - affectedCalls > 0 && (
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
                {filterCount - affectedCalls}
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
            // The groups of those calls the user saw stay open; the rest of the
            // run comes back closed, unless the user turned Expand all on.
            if (handoffExpanded)
              setGroupState((prev) => ({ ...prev, all: false }));
            setHandoffExpanded(false);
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
            onChange={(value) => {
              setFilters((current) => withStatusChip(current, value));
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
            sx={{ columnGap: 2, rowGap: 1.25 }}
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
              <EmptyState
                icon="solar:hourglass-linear"
                title="Loading calls…"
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
                title="No calls match that filter"
              />
            ) : (
              <TraceTable
                key={groupBy}
                columns={shownColumns}
                groups={groups}
                rows={groupBy ? null : tasks}
                evals={shownEvals}
                subGoalEvals={subGoalEvals}
                groupView={groupView}
                onGroupViewChange={setGroupView}
                expandedForRef={expandedForRef}
                firstColumnLabel={
                  groupBy
                    ? GROUPINGS.find((g) => g.id === groupBy)?.label
                    : undefined
                }
                onOpen={onOpenCall}
                activeCallId={activeCallId}
                scrollRef={tableScrollRef}
                runActive={runActive}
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
                            width={16}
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
  runTrials: PropTypes.number,
  // A new simulation opens the run plan, which sets its trials.
  trialsInPlan: PropTypes.bool,
  rerunDisabledReason: PropTypes.string,
  // Told whether the run has any call that can be ticked for a re-run.
  onTickableChange: PropTypes.func,
  // Told the calls request's error, or null once it loads or the table unmounts.
  onLoadErrorChange: PropTypes.func,
  finishedOnly: PropTypes.bool,
  liveTrials: PropTypes.arrayOf(PropTypes.object),
  finishedCount: PropTypes.number,
};
