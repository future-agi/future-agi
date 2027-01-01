import { useImperativeHandle, useState, type ReactNode, type Ref } from "react";
import { Box, ClickAwayListener } from "@mui/material";
import { runnableScenarioKey } from "src/api/simulate-environments/scenarioSelection";
import resolveScenarioSelection from "../resolveScenarioSelection";
import usePlanSelectionSync from "../usePlanSelectionSync";
import useSelection from "../useSelection";
import ScenarioSelectionActions from "./ScenarioSelectionActions";
import ScenarioSelectionMenus from "./ScenarioSelectionMenus";
import ScenarioSuitesBar from "./ScenarioSuitesBar";
import type { ScenarioAccess } from "./scenarioAccess";
import useBulkScenarioActions from "./useBulkScenarioActions";
import usePublishSelection from "./usePublishSelection";
import type { ScenarioFilterState } from "./useScenarioFilters";
import type { ScenarioSuites } from "./useScenarioSuites";
import useSelectionDismissal from "./useSelectionDismissal";
import type {
  AmendScenarios,
  PendingBulkAction,
  PendingDelete,
  ResolveSelection,
  RunningValidation,
  ScenarioEnv,
  ScenarioPage,
  ScenarioRow,
  ScenarioSelection,
  StartRun,
} from "./scenariosStep.types";

interface ScenarioSelectableListProps {
  env: ScenarioEnv;
  access: ScenarioAccess;
  filter: ScenarioFilterState;
  pageData: ScenarioPage;
  suites: ScenarioSuites;
  amend: AmendScenarios;
  runningValidation?: RunningValidation;
  // The bootstrap rows, which name the picked scenarios in the chat.
  suiteRows: ScenarioRow[];
  // Every scenario in the environment, whatever the search and filters leave.
  scenarioCount: number;
  showSuites: boolean;
  canEditMustPass: boolean;
  setPendingDelete: (pending: PendingDelete) => void;
  setPendingBulkAction: (pending: PendingBulkAction) => void;
  // Whether the tab has a drawer or dialog open over the list.
  overlayOpen: boolean;
  runPlan: { keys?: string[]; exclude?: string[] } | null;
  trialsInPlan: boolean;
  onRunPlanKeysChange?: (keys?: string[], exclude?: string[]) => void;
  onStartRun?: StartRun;
  runBlockedReason?: string;
  resetSelectionRef: Ref<ScenarioSelection["reset"]>;
  // Shown instead of the list: its first load failed, or there is nothing in it.
  placeholder: ReactNode;
  notices: ReactNode;
  toolbar: ReactNode;
  validatingLine: ReactNode;
  proofBar: ReactNode;
  renderTable: (selection: ScenarioSelection) => ReactNode;
}

// The list with what its ticks drive: the selection bar, the suites bar, the chat's chip and the run plan. The ticks
// are kept here, below the tab, so a tick doesn't render the toolbar, the proof bar or the drawers again.
export default function ScenarioSelectableList({
  env,
  access,
  filter,
  pageData,
  suites,
  amend,
  runningValidation,
  suiteRows,
  scenarioCount,
  showSuites,
  canEditMustPass,
  setPendingDelete,
  setPendingBulkAction,
  overlayOpen,
  runPlan,
  trialsInPlan,
  onRunPlanKeysChange,
  onStartRun,
  runBlockedReason,
  resetSelectionRef,
  placeholder,
  notices,
  toolbar,
  validatingLine,
  proofBar,
  renderTable,
}: ScenarioSelectableListProps) {
  const [tagAnchor, setTagAnchor] = useState<HTMLElement | null>(null);
  const [suiteAnchor, setSuiteAnchor] = useState<HTMLElement | null>(null);
  // Repeats (k) for a selection run: how many times each selected scenario is
  // re-run. Lives here (the selection bar is presentational) and rides the run
  // URL as ?trials=k. Default single-shot.
  const [trials, setTrials] = useState(1);
  const sel = useSelection(pageData.total);
  useImperativeHandle(resetSelectionRef, () => sel.reset, [sel.reset]);

  // Resolve the selection against the current filter, server-side. The
  // selection holds row ids; `pick` projects each taken row.
  const resolveSelection: ResolveSelection = (pick) =>
    resolveScenarioSelection(env?.id, {
      search: filter.query,
      filters: filter.listFilters,
      mode: sel.mode,
      marked: sel.idList,
      pick,
    });
  const selSig = `${sel.mode}:${sel.count}:${sel.idList.join(",")}`;
  usePlanSelectionSync({
    envId: env?.id,
    selection: sel,
    selectionSig: selSig,
    filtered: filter.hasSearchOrFilters,
    resolveFiltered: () => resolveSelection(runnableScenarioKey),
    planOpen: Boolean(runPlan),
    planKeys: runPlan?.keys,
    planExclude: runPlan?.exclude,
    onPlanKeysChange: onRunPlanKeysChange,
  });
  usePublishSelection(sel, selSig, suiteRows);
  const handleClickAway = useSelectionDismissal({
    hasSelection: sel.count > 0,
    overlayOpen: overlayOpen || !!tagAnchor || !!suiteAnchor,
    clearSelection: sel.clear,
  });
  const bulk = useBulkScenarioActions({
    envId: env?.id,
    versioningEnabled: access.versioningEnabled,
    sel,
    resolveSelection,
    suites,
    amend,
    runningValidation,
    setPendingDelete,
    setPendingBulkAction,
  });

  if (placeholder) return placeholder;

  const selecting = !access.rowsLocked && sel.count > 0;
  return (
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
        {notices}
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
          <Box aria-hidden={selecting ? true : undefined}>{toolbar}</Box>
          {selecting && (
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
              onStartRun={onStartRun}
              runBlockedReason={runBlockedReason}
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

        {validatingLine}
        {showSuites && (
          <ScenarioSuitesBar
            envId={env?.id}
            suites={suites}
            filter={filter}
            sel={sel}
            resolveSelection={resolveSelection}
            totalCount={scenarioCount}
            matchCount={pageData.total}
            readOnly={access.editLocked}
            trials={trials}
            onStartRun={onStartRun}
          />
        )}
        {proofBar}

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
          {renderTable(sel)}
        </Box>
      </Box>
    </ClickAwayListener>
  );
}
