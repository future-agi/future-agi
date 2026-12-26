import { useEffect, useMemo, useState } from "react";
import { Alert, Box, Button, ClickAwayListener } from "@mui/material";
import PropTypes from "prop-types";

import { runnableScenarioKey } from "src/api/simulate-environments/scenarioSelection";
import {
  useAmendScenarios,
  useHarnessScenarios,
  useRunningScenarioValidation,
} from "src/api/simulate-environments/scenariosHooks";
import { useEnvironmentVersions } from "src/api/simulate-environments/versions";
import {
  isScenarioSampleMode,
  SAMPLE_PAGE_SIZE,
} from "src/api/simulate-environments/scenariosSampleMode";
import EmptyState from "../../components/EmptyState";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import BlockedHandoffAlert from "../../evidence/BlockedHandoffAlert";
import DraftImports from "../../evidence/DraftImports";
import ScenarioToolbar from "./ScenarioToolbar";
import PagedScenarioViews from "./PagedScenarioViews";
import ScenarioHistoryDrawer from "./ScenarioHistoryDrawer";
import { ENV_SHAPE, ENV_STATE_SHAPE } from "./scenarios.shapes";
import { isBeingValidated } from "./lifecycleView";
import { groupScenariosByBatch } from "./scenarioBatchUtils";
import useScenarioPage, { PAGE_SIZE } from "./useScenarioPage";
import resolveScenarioSelection from "./resolveScenarioSelection";
import usePlanSelectionSync from "./usePlanSelectionSync";
import useSelection from "./useSelection";
import AddScenariosButton from "./step/AddScenariosButton";
import ScenarioConfirmDialogs from "./step/ScenarioConfirmDialogs";
import ScenarioDetailDrawers from "./step/ScenarioDetailDrawers";
import ScenarioImportDrawers from "./step/ScenarioImportDrawers";
import ScenarioNeedsReview from "./step/ScenarioNeedsReview";
import ScenarioProofBar from "./step/ScenarioProofBar";
import ScenarioQualityReview from "./step/ScenarioQualityReview";
import ScenarioSelectionActions from "./step/ScenarioSelectionActions";
import ScenarioSelectionMenus from "./step/ScenarioSelectionMenus";
import ScenarioSuitesBar from "./step/ScenarioSuitesBar";
import ScenarioSuitesManager from "./step/ScenarioSuitesManager";
import ScenarioToolbarActions from "./step/ScenarioToolbarActions";
import ScenariosEmptyState from "./step/ScenariosEmptyState";
import ValidatingLine from "./step/ValidatingLine";
import { scenarioAccess } from "./step/scenarioAccess";
import { filterFieldsOf } from "./step/scenarioFilters";
import useBulkScenarioActions from "./step/useBulkScenarioActions";
import useHiddenGroups from "./step/useHiddenGroups";
import useOpenScenarioFromUrl from "./step/useOpenScenarioFromUrl";
import usePublishSelection from "./step/usePublishSelection";
import useQualityReview from "./step/useQualityReview";
import useScenarioFilters from "./step/useScenarioFilters";
import useScenarioImports from "./step/useScenarioImports";
import useScenarioRowActions from "./step/useScenarioRowActions";
import useScenarioSuites from "./step/useScenarioSuites";
import useSelectionDismissal from "./step/useSelectionDismissal";

// Scenarios tab body. The scenarios are already here — derived when the
// environment is built — so the page leads with them: one toolbar (search,
// filter, display, coverage, add) over the list, per-row editing behind the
// pencil. Two views of the same rows share the toolbar so filters survive a
// view switch, and coverage reads the same search and filters as the list.
export default function ScenariosStep({
  env,
  envState,
  locked = false,
  lockReason = null,
  onStartRun,
  runDialogOpen = false,
  runPlan = null,
  trialsInPlan = false,
  onRunPlanKeysChange,
  canRun = false,
  runBlockedReason,
  onOpenOverview,
}) {
  const { canEdit } = useSimulationAccess();
  const access = scenarioAccess({ env, locked, lockReason, canEdit });
  const {
    versioningEnabled,
    isBenchmark,
    evidenceEnvId,
    rowsLocked,
    editLocked,
    editHint,
    addLockReason,
  } = access;
  const amend = useAmendScenarios(env?.id);
  const envVersionsQuery = useEnvironmentVersions(env?.id, {
    enabled: Boolean(env?.id && versioningEnabled),
  });
  const envVersionLabel =
    envVersionsQuery.data?.environment?.find((version) => version.isDefault)
      ?.label ?? null;
  const suites = useScenarioSuites(env?.id, versioningEnabled);
  const { namedSuites } = suites;
  const imports = useScenarioImports(env?.id, access);

  const [tagsAndSuitesOpen, setTagsAndSuitesOpen] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [qualityReviewOpen, setQualityReviewOpen] = useState(false);
  const [suiteAnchor, setSuiteAnchor] = useState(null);
  const [tagAnchor, setTagAnchor] = useState(null);
  const [view, setView] = useState("table");
  const [rowHeight, setRowHeight] = useState("Short");
  // Repeats (k) for a selection run — how many times each selected scenario is
  // re-run. Lives here (the selection bar is presentational) and rides the run
  // URL as ?trials=k. Default single-shot.
  const [trials, setTrials] = useState(1);
  const [editing, setEditing] = useState(null);
  // The row opened in full from the table (the scenario drawer).
  const [openRow, setOpenRow] = useState(null);
  // A pending delete awaiting confirmation. Server deletes have no undo (there is
  // no create route to restore from), so a drop is confirmed first, then run.
  // { count, resolve: () => Promise<string[]> } — resolve yields the names to drop.
  const [pendingDelete, setPendingDelete] = useState(null);
  const [pendingBulkAction, setPendingBulkAction] = useState(null);
  // Grouping axis. Users read the scenarios differently depending on what
  // they're after: by goal for coverage, by persona to spot a caller type the
  // agent handles badly, by sub-goal to see which step everyone lands on. Left
  // undefined until the user picks one, so the server's default (goal) drives
  // the initial view without writing that choice into local state (which would
  // trip the query-reset effect below on first load).
  const [groupBy, setGroupByRaw] = useState(undefined);
  const setGroupBy = (next) => {
    setGroupByRaw(next);
    hidden.showAllGroups();
    // Grouping changes no match, so the pick stays.
    setPage(0);
  };

  const selected = useMemo(
    () => envState?.scenarios || [],
    [envState?.scenarios],
  );

  // ── Server-side pagination + predicate selection ─────────────────────────
  // The list is read one page at a time from the harness scenarios endpoint
  // through useScenarioPage — search, filters, grouping and page are all query
  // params the server answers — and selection is a predicate (useSelection) so
  // "select all N matching" never needs every id loaded.
  const [page, setPage] = useState(0);
  // A change to the search or the filters moves the matching set, so each change handler in useScenarioFilters goes
  // back to the first page and drops an all-matching pick; ticked rows stay. Not in an effect, which reset a tick late.
  const resetView = () => {
    setPage(0);
    sel.resetRef.current({ keepPicked: true });
  };
  const filter = useScenarioFilters(namedSuites, resetView);
  const { query, listFilters, hasSearchOrFilters } = filter;
  // Sample mode (?scnSample) pages the 20-row captured suite in smaller pages so
  // the pager is exercisable; the live default is PAGE_SIZE (25).
  const pageSize = isScenarioSampleMode() ? SAMPLE_PAGE_SIZE : PAGE_SIZE;
  const pageData = useScenarioPage({
    jobId: env?.id,
    search: query,
    filters: listFilters,
    groupBy,
    page,
    pageSize,
  });
  // The grouping the server actually applied (its default until the user picks).
  const activeGroupBy = groupBy ?? pageData.groupBy;
  const sel = useSelection(pageData.total);
  // The unfiltered suite size. The heading, the empty-state gate and the
  // toolbar's "N of M" want the whole suite — the filtered list `total` shrinks
  // under a search/filter, and the bootstrap `envState.scenarios` goes stale
  // after an amend. A tiny page-0/limit-1 query with no search/filters returns
  // just the count and refetches with the list after an amend (shared key
  // prefix). Falls back to the bootstrap length until it resolves.
  const suiteQuery = useHarnessScenarios({
    jobId: env?.id,
    page: 0,
    pageSize: 1,
  });
  const suiteTotal = suiteQuery.data?.total ?? selected.length;
  // Every scenario in the environment, whatever the search and filters leave.
  const scenarioCount = suiteTotal || pageData.total;
  // A failed first load takes the whole tab. Later failures keep the rows
  // on screen and show an inline retry.
  const loadFailed = pageData.isError || suiteQuery.isError;
  useOpenScenarioFromUrl(env?.id, setOpenRow);
  const retryLoad = () =>
    Promise.all(
      [pageData, suiteQuery]
        .filter((query) => query.isError)
        .map((query) => query.refetch()),
    );
  // Retrying a failed first load clears its error, and with no rows yet the tab
  // would say the environment has no scenarios. The failure stays up instead.
  const [retryingFirstLoad, setRetryingFirstLoad] = useState(false);
  const retryFirstLoad = async () => {
    setRetryingFirstLoad(true);
    await retryLoad();
    setRetryingFirstLoad(false);
  };
  // With every scenario archived the list is empty, but they can still be restored from it.
  const archivedCount = pageData.proofCounts?.archived ?? 0;
  const hasScenarios = suiteTotal > 0 || archivedCount > 0;

  // Deleting the last rows of the last page shrinks the suite, so the current
  // page can fall past the new last page — the server then 404s that page and
  // the pager loops. Clamp back onto the last real page once the refetched
  // count is in.
  useEffect(() => {
    if (!pageData.loading && page > 0 && page >= pageData.pageCount) {
      setPage(Math.max(0, pageData.pageCount - 1));
    }
  }, [page, pageData.pageCount, pageData.loading]);

  const hasStates = Boolean(pageData.proofCounts);
  // Benchmark tasks are graded by the benchmark, so they get no proof State
  // filter, no not-proved count and no validation poll.
  const showProofStates = hasStates && !isBenchmark;
  const filterFields = useMemo(
    () =>
      filterFieldsOf({
        showProofStates,
        namedSuites,
        versioningEnabled,
        fields: pageData.fields,
        levelLabels: pageData.levelLabels,
      }),
    [
      showProofStates,
      namedSuites,
      versioningEnabled,
      pageData.fields,
      pageData.levelLabels,
    ],
  );
  // The rows a running validation is proving read Validating.
  const { data: runningValidation } = useRunningScenarioValidation(
    versioningEnabled && showProofStates ? env?.id : null,
  );
  const hidden = useHiddenGroups(
    pageData,
    JSON.stringify([query, listFilters, groupBy]),
  );
  const clearFilters = () => {
    filter.clearFilters();
    hidden.showAllGroups();
  };

  // Resolve the selection against the current filter, server-side. The
  // selection holds row ids; `pick` projects each taken row.
  const resolveSelection = (pick) =>
    resolveScenarioSelection(env?.id, {
      search: query,
      filters: listFilters,
      mode: sel.mode,
      marked: sel.idList,
      pick,
    });
  const selSig = `${sel.mode}:${sel.count}:${sel.idList.join(",")}`;
  usePlanSelectionSync({
    envId: env?.id,
    selection: sel,
    selectionSig: selSig,
    filtered: hasSearchOrFilters,
    resolveFiltered: () => resolveSelection(runnableScenarioKey),
    planOpen: Boolean(runPlan),
    planKeys: runPlan?.keys,
    planExclude: runPlan?.exclude,
    onPlanKeysChange: onRunPlanKeysChange,
  });
  usePublishSelection(sel, selSig, selected);

  const overlayOpen =
    runDialogOpen ||
    !!openRow ||
    !!editing ||
    !!pendingDelete ||
    !!pendingBulkAction ||
    !!tagAnchor ||
    !!suiteAnchor ||
    tagsAndSuitesOpen ||
    historyOpen ||
    qualityReviewOpen ||
    imports.addOpen ||
    !!imports.importId;
  const handleClickAway = useSelectionDismissal({
    hasSelection: sel.count > 0,
    overlayOpen,
    clearSelection: sel.clear,
  });

  const canEditMustPass = Boolean(
    pageData.scenarioEditing?.editable_fields?.includes("must_pass"),
  );
  const rowActions = useScenarioRowActions({
    envId: env?.id,
    rows: pageData.rows,
    editLocked,
    amend,
    setOpenRow,
    setPendingDelete,
    setPendingBulkAction,
  });
  const onToggleMustPass = canEditMustPass
    ? rowActions.toggleRowMustPass
    : undefined;
  const onFilterNotProved = showProofStates
    ? filter.handleFilterNotProved
    : undefined;
  const bulk = useBulkScenarioActions({
    envId: env?.id,
    versioningEnabled,
    sel,
    resolveSelection,
    suites,
    amend,
    runningValidation,
    setPendingDelete,
    setPendingBulkAction,
  });
  const startRun = canRun && onStartRun ? onStartRun : undefined;

  const suiteQualityReviewCounts = suiteQuery.data?.qualityReviewCounts ?? null;
  const { qualityReviewItems, qualityReviewSummary } = useQualityReview({
    rows: pageData.rows,
    counts: suiteQualityReviewCounts,
    totalScenarioCount: scenarioCount,
    versioningEnabled,
  });
  const showSuites =
    Boolean(env?.id) && (versioningEnabled || namedSuites.length > 0);

  return (
    // The tab's height: the toolbar keeps its size and the table's box fills the
    // rest, scrolling on its own. It never drops below a few rows; on a short
    // panel the panel scrolls instead.
    <Box
      sx={{ p: 2, height: "100%", display: "flex", flexDirection: "column" }}
    >
      {imports.activeBlockedHandoff ? (
        <BlockedHandoffAlert
          handoff={imports.activeBlockedHandoff}
          buildStatus={env?.buildStatus}
          lockReason={addLockReason}
          onOpenOverview={
            onOpenOverview
              ? () => {
                  imports.dismissBlockedHandoff();
                  onOpenOverview();
                }
              : undefined
          }
          onDismiss={imports.dismissBlockedHandoff}
        />
      ) : null}
      {(loadFailed || retryingFirstLoad) && !pageData.rows.length ? (
        <EmptyState
          icon="solar:danger-triangle-linear"
          title="Couldn't load scenarios"
          body="Something went wrong loading this environment's scenarios. Try again."
          action={
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={retryingFirstLoad}
              onClick={retryFirstLoad}
            >
              {retryingFirstLoad ? "Retrying…" : "Retry"}
            </Button>
          }
        />
      ) : !hasScenarios ? (
        <ScenariosEmptyState
          onAdd={imports.openAdding}
          lockReason={addLockReason}
        />
      ) : (
        <ClickAwayListener onClickAway={handleClickAway}>
          <Box
            role="presentation"
            sx={{
              flex: 1,
              minHeight: 320,
              minWidth: 0,
              display: "flex",
              flexDirection: "column",
            }}
          >
            {loadFailed && (
              <Alert
                severity="error"
                sx={{ mb: 2, flexShrink: 0 }}
                action={
                  <Button
                    variant="outlined"
                    color="inherit"
                    size="small"
                    onClick={retryLoad}
                  >
                    Retry
                  </Button>
                }
              >
                Couldn&apos;t refresh the scenarios. Showing the last loaded
                list.
              </Alert>
            )}
            {editHint && (
              <Alert
                severity="info"
                sx={{ mb: 2, typography: "s3", flexShrink: 0 }}
              >
                {editHint}
              </Alert>
            )}
            {/* The bulk-action bar covers the toolbar's row while a selection is
                active. Both sit in one grid cell, the toolbar staying mounted
                underneath, so the row keeps the toolbar's height (no shift when
                selecting) and only grows when the bar needs more, never
                clipping its buttons. Clearing the selection reveals the toolbar. */}
            <Box
              sx={{
                display: "grid",
                flexShrink: 0,
                "& > *": { gridArea: "1 / 1", minWidth: 0 },
              }}
            >
              <Box
                aria-hidden={!rowsLocked && sel.count > 0 ? true : undefined}
              >
                <ScenarioToolbar
                  query={query}
                  onQueryChange={filter.handleQueryChange}
                  view={view}
                  onViewChange={setView}
                  rowHeight={rowHeight}
                  onRowHeightChange={setRowHeight}
                  groupBy={activeGroupBy}
                  onGroupByChange={setGroupBy}
                  groupings={pageData.groupings}
                  filterFields={filterFields}
                  filters={filter.filters}
                  onApplyFilters={(result) =>
                    filter.applyFilters(result, filterFields)
                  }
                  filterCount={filter.filterCount}
                  actions={
                    <>
                      <ScenarioToolbarActions
                        envId={env?.id}
                        versioningEnabled={versioningEnabled}
                        showSuites={showSuites}
                        filter={filter}
                        historyOpen={historyOpen}
                        onOpenSuites={() => setTagsAndSuitesOpen(true)}
                        onToggleHistory={() => setHistoryOpen((was) => !was)}
                      />
                      <ScenarioNeedsReview
                        envId={env?.id}
                        access={access}
                        proofCounts={pageData.proofCounts}
                        runningValidation={runningValidation}
                        draftImports={imports.draftImports}
                        qualityReviewSummary={qualityReviewSummary}
                        envVersionLabel={envVersionLabel}
                        onReviewNotProved={filter.handleFilterNotProved}
                        onResumeImport={imports.resumeImport}
                        onOpenQualityReview={() => setQualityReviewOpen(true)}
                      />
                    </>
                  }
                  rightAction={
                    <AddScenariosButton
                      onClick={imports.openAdding}
                      lockReason={addLockReason}
                    />
                  }
                />
              </Box>
              {!rowsLocked && sel.count > 0 && (
                <ScenarioSelectionActions
                  env={env}
                  access={access}
                  filter={filter}
                  pageData={pageData}
                  sel={sel}
                  resolveSelection={resolveSelection}
                  bulk={bulk}
                  canEditMustPass={canEditMustPass}
                  trials={trials}
                  onTrialsChange={trialsInPlan ? undefined : setTrials}
                  onStartRun={startRun}
                  runBlockedReason={
                    onStartRun && !canRun ? runBlockedReason : undefined
                  }
                  onTag={setTagAnchor}
                  onSuite={setSuiteAnchor}
                >
                  <ScenarioSelectionMenus
                    envId={env?.id}
                    sel={sel}
                    resolveSelection={resolveSelection}
                    suites={suites}
                    tagAnchor={tagAnchor}
                    suiteAnchor={suiteAnchor}
                    onCloseTag={() => setTagAnchor(null)}
                    onCloseSuite={() => setSuiteAnchor(null)}
                    onSelectSuite={filter.handleSelectSuite}
                  />
                </ScenarioSelectionActions>
              )}
            </Box>

            <ValidatingLine runningValidation={runningValidation} />
            {showSuites && (
              <ScenarioSuitesBar
                envId={env?.id}
                suites={suites}
                filter={filter}
                sel={sel}
                resolveSelection={resolveSelection}
                totalCount={scenarioCount}
                matchCount={pageData.total}
                readOnly={editLocked}
                trials={trials}
                onStartRun={startRun}
              />
            )}
            <ScenarioProofBar
              envId={env?.id}
              access={access}
              filter={filter}
              pageData={pageData}
              suiteTotal={scenarioCount}
              archivedCount={archivedCount}
              onFilterNotProved={onFilterNotProved}
            />

            {/* The table's own bordered box, its edges on the toolbar's. */}
            <Box
              sx={{
                flex: 1,
                minHeight: 0,
                display: "flex",
                flexDirection: "column",
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "8px",
                overflow: "hidden",
              }}
            >
              {!editLocked && evidenceEnvId ? (
                <DraftImports
                  envId={evidenceEnvId}
                  onResume={imports.resumeImport}
                />
              ) : null}
              <PagedScenarioViews
                pageData={pageData}
                selection={sel}
                env={env}
                view={view}
                hiddenGroupIds={hidden.hiddenGroupIds}
                onHideGroup={hidden.toggleGroupHidden}
                onEdit={setEditing}
                onRemove={rowActions.removeScenario}
                onOpen={setOpenRow}
                onToggleMustPass={onToggleMustPass}
                onValidateRow={
                  !isBenchmark && pageData.proofCounts
                    ? rowActions.validateSingleRow
                    : undefined
                }
                onArchiveRow={
                  pageData.proofCounts ? rowActions.archiveRowAction : undefined
                }
                onFilterNotProved={onFilterNotProved}
                mustPassDisabled={amend.isPending}
                page={pageData.displayedPage}
                onPageChange={setPage}
                query={query}
                filters={listFilters}
                suiteHasBatches={Boolean(
                  suiteQuery.data?.rows?.some((row) => Boolean(row.batch)),
                )}
                isValidating={(row) => isBeingValidated(row, runningValidation)}
                groupBy={activeGroupBy}
                locked={rowsLocked}
                editLocked={editLocked}
                lockTooltip={access.rowsLockTooltip}
                rowHeight={rowHeight}
                readout={
                  hasSearchOrFilters || hidden.hiddenCount > 0
                    ? {
                        shown: hidden.shownAfterHiding,
                        total: suiteTotal,
                        hiddenCount: hidden.hiddenCount,
                        onShowAll: hidden.showAllGroups,
                        onClear: hasSearchOrFilters ? clearFilters : undefined,
                      }
                    : undefined
                }
              />
            </Box>
          </Box>
        </ClickAwayListener>
      )}

      <ScenarioImportDrawers
        env={env}
        evidenceEnvId={evidenceEnvId}
        imports={imports}
      />
      <ScenarioDetailDrawers
        env={env}
        access={access}
        pageData={pageData}
        amend={amend}
        openRow={openRow}
        setOpenRow={setOpenRow}
        editing={editing}
        setEditing={setEditing}
        onRemove={rowActions.removeScenario}
        onToggleMustPass={onToggleMustPass}
      />
      <ScenarioConfirmDialogs
        pendingDelete={pendingDelete}
        setPendingDelete={setPendingDelete}
        pendingBulkAction={pendingBulkAction}
        setPendingBulkAction={setPendingBulkAction}
        amend={amend}
        onDeleted={sel.reset}
      />
      {env?.id && (
        <>
          <ScenarioSuitesManager
            envId={env.id}
            open={tagsAndSuitesOpen}
            onClose={() => setTagsAndSuitesOpen(false)}
            suites={suites}
            suiteFields={suiteQuery.data?.fields}
            hasStates={hasStates}
            readOnly={editLocked}
            onShowSuite={filter.handleSelectSuite}
          />
          <ScenarioHistoryDrawer
            envId={env.id}
            open={historyOpen}
            onClose={() => setHistoryOpen(false)}
            scenarioCount={scenarioCount}
            batchCount={
              activeGroupBy === "batch" &&
              Object.keys(pageData.groupCountsByKey || {}).length > 0
                ? Object.keys(pageData.groupCountsByKey).length
                : pageData.rows.some((row) => Boolean(row.batch))
                  ? groupScenariosByBatch(pageData.rows).length
                  : undefined
            }
          />
          <ScenarioQualityReview
            envId={env.id}
            open={qualityReviewOpen}
            onClose={() => setQualityReviewOpen(false)}
            rows={pageData.rows}
            items={qualityReviewItems}
            totalScenarioCount={scenarioCount}
            counts={suiteQualityReviewCounts}
            locked={editLocked}
            onOpenRow={setOpenRow}
          />
        </>
      )}
    </Box>
  );
}

ScenariosStep.propTypes = {
  lockReason: PropTypes.string,
  env: ENV_SHAPE.isRequired,
  envState: ENV_STATE_SHAPE.isRequired,
  locked: PropTypes.bool,
  // Starts a run scoped to the selected scenarios × trials — (ids, trials).
  onStartRun: PropTypes.func,
  runDialogOpen: PropTypes.bool,
  // The open run plan, null while it is closed; its keys are undefined while it runs every scenario.
  // The open run plan's pick: only keys, or every scenario but exclude.
  runPlan: PropTypes.shape({
    keys: PropTypes.arrayOf(PropTypes.string),
    exclude: PropTypes.arrayOf(PropTypes.string),
  }),
  // Runs open the run plan, which sets trials; the selection bar has no picker of its own.
  trialsInPlan: PropTypes.bool,
  // (keys) when the table's pick changes while the run plan is open.
  onRunPlanKeysChange: PropTypes.func,
  // Whether the env is runnable; gates the selection bar's Run button.
  canRun: PropTypes.bool,
  // Why it can't run yet; Run shows disabled with this instead of hiding.
  runBlockedReason: PropTypes.string,
  // Navigates to the environment's Overview tab (e.g. from a blocked hand-off alert).
  onOpenOverview: PropTypes.func,
};
