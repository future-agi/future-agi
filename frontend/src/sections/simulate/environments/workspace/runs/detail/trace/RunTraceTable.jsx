import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Box, Button, IconButton, Skeleton, Stack } from "@mui/material";

import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";

import SectionCard from "../../../../components/SectionCard";
import EmptyState from "../../../../components/EmptyState";
import EvalColumnActions from "../EvalColumnActions";
import TraceTable from "./TraceTable";
import { TraceColumnsPicker } from "./TracePickers";
import StatusFilterChips from "./StatusFilterChips";
import TraceFilterButton from "./TraceFilterButton";
import TracePager from "./TracePager";
import TraceRowsSkeleton from "./TraceRowsSkeleton";
import TraceSelectionActions from "./TraceSelectionActions";
import TraceSelectionBanner from "./TraceSelectionBanner";
import TraceTableSkeleton from "./TraceTableSkeleton";
import TraceViewControls from "./TraceViewControls";
import {
  countFilterValues,
  panelResultToFilters,
  statusChipOf,
  toServerFilters,
  withStatusChip,
} from "./traceFilters";
import {
  SCENARIO_CHIPS,
  VOICE_ONLY_COLUMNS,
  isChatRun,
} from "./traceTable.constants";
import useAskTickedCalls from "./useAskTickedCalls";
import useFinishedCallScope from "./useFinishedCallScope";
import useTableBoxHeight from "./useTableBoxHeight";
import useTraceCalls, { PAGE_SIZE } from "./useTraceCalls";
import useTraceColumns from "./useTraceColumns";
import useTraceFilterFields from "./useTraceFilterFields";
import useTraceGroupView from "./useTraceGroupView";
import useTraceSelection from "./useTraceSelection";

// The per-call table owns server-backed grouping, filtering, columns and paging
// for read-only execution results.
export default function RunTraceTable({
  executionId,
  onOpenCall,
  onQueryChange,
  initialFilters = {},
  activeCallId = null,
  activePage = null,
  evalActions,
  onRerunScenarios,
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
  const [filters, setFilters] = useState(initialFilters);
  const { groupView, setGroupView, expandAll, collapseAll, endHandoff } =
    useTraceGroupView(groupBy, !!initialFilters.callExecutionId?.length);
  const expandedForRef = useRef(null);

  const serverFilters = useMemo(() => toServerFilters(filters), [filters]);
  const {
    filters: scopedFilters,
    empty: emptyScope,
    serverFinishedFiltered,
    unfinishedCallIds,
  } = useFinishedCallScope({
    finishedOnly,
    finishedCount,
    liveTrials,
    serverFilters,
  });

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
      filters: scopedFilters,
      groupBy,
      // One row per scenario, its trials nested.
      unit: "scenario",
    }),
    [page, scopedFilters, groupBy],
  );
  useEffect(() => {
    onQueryChange?.(listQuery);
  }, [listQuery, onQueryChange]);
  // Unmounting (another tab) takes the table's state with it.
  useEffect(() => () => onQueryChange?.(null), [onQueryChange]);

  const {
    tasks,
    groups,
    count,
    statusCounts: callStatusCounts,
    scenarioStatusCounts,
    totalPages,
    columns,
    facets,
    levelLabels,
    agentType,
    runActive,
    isLoading,
    isFirstLoad,
    error,
    refetch,
  } = useTraceCalls({
    executionId,
    listQuery,
    finishedOnly,
    emptyScope,
    serverFinishedFiltered,
    liveTrials,
    liveViewEnabled,
  });

  useEffect(() => {
    if (finishedOnly && !isLoading && page > totalPages) {
      setPage(totalPages);
    }
  }, [finishedOnly, isLoading, page, totalPages]);
  // Unless a filter narrows its counts, the header reads the run from this
  // table's response on this tab, so a failed calls request is its failed
  // load too.
  useEffect(() => {
    onLoadErrorChange?.(error ?? null);
  }, [error, onLoadErrorChange]);
  useEffect(() => () => onLoadErrorChange?.(null), [onLoadErrorChange]);

  const selection = useTraceSelection({
    executionId,
    tasks,
    count,
    serverFilters,
    scopedFilters,
    settled: !isLoading && !error,
    canRerun: !!onRerunScenarios,
    finishedOnly,
    unfinishedCallIds,
  });
  const { tableSelection } = selection;
  const unitSingular = isBenchmark ? "task" : "scenario";
  const unitPlural = isBenchmark ? "tasks" : "scenarios";
  const { askCalls, askLimitReason } = useAskTickedCalls({
    selection,
    unitPlural,
    onAskCalls,
  });

  const chatRun = isChatRun(agentType, tasks);
  const anyGroupOpen = groupView.all || groupView.expanded.size > 0;
  const {
    visibleColumns,
    setVisibleColumns,
    hiddenEvals,
    setHiddenEvals,
    pickerEvals,
    tableColumns,
    shownEvals,
    subGoalEvals,
    showsSubGoalEvals,
  } = useTraceColumns({
    columns,
    chatRun,
    foldedGroups: !!groupBy && !anyGroupOpen,
    waiting: isLoading || !!error,
  });

  // Counted under every filter but status, so the chips don't empty each other.
  // The table asks for scenario rows, so their chips show from the first load;
  // a server that answers with calls gets the call chips.
  const scenarioChips = !!scenarioStatusCounts || isFirstLoad;
  const { groupings, filterFields } = useTraceFilterFields({
    facets,
    levelLabels,
    scenarioChips,
  });
  const chipKey = scenarioChips ? "scenario_result" : "status";
  const chipCounts = scenarioStatusCounts ?? callStatusCounts;
  const statusCounts = useMemo(
    () => ({
      all: Object.values(chipCounts).reduce((sum, count) => sum + count, 0),
      ...chipCounts,
    }),
    [chipCounts],
  );

  // The panel edits its own fields; the affected-calls scope shows as its own
  // chip, so the Filter button counts only the panel's.
  const { callExecutionId, ...panelFilters } = filters;
  const applyPanel = (result) => {
    // A call link's scope isn't a panel field: keep it.
    setFilters({
      ...panelResultToFilters(result),
      ...(callExecutionId && { callExecutionId }),
    });
    setPage(1);
  };
  const dismissAffected = () => {
    setFilters(({ callExecutionId: _ids, ...rest }) => rest);
    endHandoff();
    setPage(1);
  };
  const clearFilters = () => {
    setFilters({});
    endHandoff();
    setPage(1);
  };
  const changeGroupBy = (value) => {
    setGroupBy(value);
    // The open call's group has to open again under the new axis.
    expandedForRef.current = null;
    setPage(1);
  };

  // Like a "select all" box: on only while every group on screen is open,
  // however they were opened.
  const allOpen =
    groups.length > 0 &&
    groups.every((g) => groupView.all || groupView.expanded.has(g.label));
  const groupLabel = groupBy
    ? groupings.find((g) => g.id === groupBy)?.label
    : undefined;

  const bannerShown =
    selection.hasSelection &&
    (selection.allMatching || (selection.pageChecked && totalPages > 1));
  const pagerShown = !isLoading && count > 0 && totalPages > 1;
  const { boxRef, toolbarRef, height } = useTableBoxHeight({
    bannerShown,
    pagerShown,
  });
  // A pager click opens the new page at its first row. Not on a drawer step:
  // there the open call's row scrolls itself into view. The table scrolls in
  // its own box, so its head and group rows can stay pinned.
  const tableScrollRef = useRef(null);
  const openPage = (value) => {
    setPage(value);
    tableScrollRef.current?.scrollTo?.({ top: 0 });
  };

  const renderEvalMenuButton = useCallback(
    (e) => (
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
    ),
    [],
  );

  const renderRows = () => {
    if (isFirstLoad) return <TraceTableSkeleton />;
    if (isLoading)
      return (
        <TraceRowsSkeleton
          columns={tableColumns}
          scored={[
            ...(showsSubGoalEvals
              ? subGoalEvals.map((e) => ({ ...e, group: "Sub-goal Results" }))
              : []),
            ...shownEvals.map((e) => ({ ...e, group: "Evaluations" })),
          ]}
          firstColumnLabel={groupLabel || "Run details"}
          selectable={!!tableSelection}
          evalMenus={!!evalActions}
          isBenchmark={isBenchmark}
          groups={groupBy ? (anyGroupOpen ? "open" : "closed") : undefined}
        />
      );
    if (error)
      return (
        <EmptyState
          icon="solar:danger-triangle-linear"
          title="Couldn't load calls"
          body="Something went wrong loading this run's calls. Try again."
          action={
            <Button
              size="small"
              variant="outlined"
              onClick={() => refetch?.()}
            >
              Try again
            </Button>
          }
        />
      );
    if (tasks.length === 0)
      return (
        <EmptyState
          icon="solar:filter-linear"
          title={
            isBenchmark
              ? "No tasks match that filter"
              : "No scenarios match that filter"
          }
          action={
            countFilterValues(filters) > 0 && (
              <Button size="small" variant="outlined" onClick={clearFilters}>
                Clear filter
              </Button>
            )
          }
        />
      );
    return (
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
        firstColumnLabel={groupLabel}
        onOpen={onOpenCall}
        activeCallId={activeCallId}
        scrollRef={tableScrollRef}
        runActive={runActive}
        chatRun={chatRun}
        isBenchmark={isBenchmark}
        renderEvalHeaderAction={evalActions ? renderEvalMenuButton : null}
        selection={tableSelection}
      />
    );
  };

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
            <TraceViewControls
              groupBy={groupBy}
              groupings={groupings}
              onGroupByChange={changeGroupBy}
              allOpen={allOpen}
              onToggleAll={() => (allOpen ? collapseAll() : expandAll(groups))}
              filterButton={
                <TraceFilterButton
                  fields={filterFields}
                  filters={panelFilters}
                  onApply={applyPanel}
                />
              }
              affectedCalls={callExecutionId?.length || 0}
              onDismissAffected={dismissAffected}
            />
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
                    // The chips and the panel's Status or Scenario result field
                    // edit the same filter; a chip lights up only when it alone
                    // describes it.
                    value={statusChipOf(filters, chipKey)}
                    counts={statusCounts}
                    chips={scenarioChips ? SCENARIO_CHIPS : undefined}
                    onChange={(value) => {
                      setFilters((current) =>
                        withStatusChip(current, value, chipKey),
                      );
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
              {selection.hasSelection && (
                <TraceSelectionActions
                  selection={selection}
                  runTrials={runTrials}
                  trialsInPlan={trialsInPlan}
                  rerunDisabledReason={rerunDisabledReason}
                  onRerunScenarios={onRerunScenarios}
                  onRerunInRun={onRerunInRun}
                  onRerunEvalsInRun={onRerunEvalsInRun}
                  onAsk={askCalls}
                  askDisabledReason={askDisabledReason || askLimitReason}
                />
              )}
            </Stack>
          </ListToolbar>
        </Box>
        <SectionCard>
          {bannerShown && (
            <TraceSelectionBanner
              selection={selection}
              count={count}
              unitSingular={unitSingular}
              unitPlural={unitPlural}
            />
          )}
          {/* A fixed-height box, like the Scenarios tab: the card keeps its size
            whatever the row count, and the pager below never moves. The table
            scrolls inside it, in its own box. */}
          <Box ref={boxRef} sx={{ height, overflowY: "auto" }}>
            {renderRows()}
          </Box>
          {pagerShown && (
            <TracePager
              page={page}
              count={count}
              totalPages={totalPages}
              onPageChange={openPage}
            />
          )}
        </SectionCard>
      </Box>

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
