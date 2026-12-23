import {
  useMemo,
  type ComponentProps,
  type ComponentType,
  type ReactNode,
} from "react";
import { Box } from "@mui/material";
import { useSnackbar } from "notistack";
import { runnableScenarioKey } from "src/api/simulate-environments/scenarioSelection";
import { focusBuilderChat } from "../../../buildEnvironment/console/builderChatFocusBus";
import { DRAFTS_COPY } from "../../workspace.constants";
import { SCENARIOS_COPY } from "../scenarios.constants";
import SelectionBarJs from "../SelectionBar";
import { pickFromRows, readTableRows } from "../usePlanSelectionSync";
import type { ScenarioAccess } from "./scenarioAccess";
import type { BulkScenarioActions } from "./useBulkScenarioActions";
import type { ScenarioFilterState } from "./useScenarioFilters";
import type {
  ResolveSelection,
  ScenarioEnv,
  ScenarioPage,
  ScenarioSelection,
  StartRun,
} from "./scenariosStep.types";

// Its `lockedRepeats = null` default reads as the type `null` from here.
const SelectionBar = SelectionBarJs as unknown as ComponentType<
  Omit<ComponentProps<typeof SelectionBarJs>, "lockedRepeats"> & {
    lockedRepeats: number | null;
  }
>;

interface RunPick {
  keys?: string[];
  exclude?: string[];
}

interface ScenarioSelectionActionsProps {
  env: ScenarioEnv;
  access: ScenarioAccess;
  filter: ScenarioFilterState;
  pageData: ScenarioPage;
  sel: ScenarioSelection;
  resolveSelection: ResolveSelection;
  bulk: BulkScenarioActions;
  canEditMustPass: boolean;
  trials: number;
  onTrialsChange?: (trials: number) => void;
  onStartRun?: StartRun;
  runBlockedReason?: string;
  onTag: (anchor: HTMLElement | null) => void;
  onSuite: (anchor: HTMLElement | null) => void;
  // The menus these actions open.
  children: ReactNode;
}

// What the selected scenarios can do, over the toolbar's row while something is selected.
export default function ScenarioSelectionActions({
  env,
  access: {
    held,
    benchmarkLocked,
    isBenchmark,
    editHint,
    editLocked,
    versioningEnabled,
    lockedRepeats,
  },
  filter: { hasSearchOrFilters, showingArchived },
  pageData,
  sel,
  resolveSelection,
  bulk,
  canEditMustPass,
  trials,
  onTrialsChange,
  onStartRun,
  runBlockedReason,
  onTag,
  onSuite,
  children,
}: ScenarioSelectionActionsProps) {
  const { enqueueSnackbar } = useSnackbar();

  const selectedVisibleRows = useMemo(
    () => pageData.rows.filter((row) => sel.isSelected(row.id)),
    [pageData.rows, sel],
  );
  const allSelectedMustPass =
    selectedVisibleRows.length > 0 &&
    selectedVisibleRows.every((row) => Boolean(row.critical));

  // The selection as the run reads it, by scenario key: every scenario but the unticked ones when the whole
  // unfiltered list is picked (so any number runs), else the picked keys. Rows only the unsaved changes add have
  // nothing saved to run.
  const resolvePick = async (): Promise<RunPick> => {
    if (sel.mode === "all" && !hasSearchOrFilters)
      return pickFromRows(await readTableRows(env?.id), sel);
    return {
      keys: (await resolveSelection(runnableScenarioKey)).filter(Boolean),
    };
  };

  // Run → start a run scoped to the selection × k. The run route reads
  // scenario keys, not row ids, so the selection is resolved to keys first.
  const handleRunSelected = async (k: number) => {
    let pick: RunPick;
    try {
      pick = await resolvePick();
    } catch {
      enqueueSnackbar("Couldn't start the run. Try again", {
        variant: "error",
      });
      return;
    }
    if (pick.keys && !pick.keys.length) {
      enqueueSnackbar(DRAFTS_COPY.saveToRunSelected, { variant: "info" });
      return;
    }
    onStartRun?.(pick.keys, lockedRepeats ?? (k || trials), {
      exclude: pick.exclude,
    });
  };

  return (
    <Box
      sx={{
        // No padding here: SelectionBar carries the toolbar's own
        // insets, so its controls land on the toolbar's edges.
        zIndex: 2,
        display: "flex",
        alignItems: "flex-start",
        bgcolor: "background.paper",
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <SelectionBar
          count={sel.count}
          onDelete={editHint ? undefined : bulk.bulkDelete}
          deleteBlockedReason={
            showingArchived ? SCENARIOS_COPY.deleteArchived : undefined
          }
          onClear={sel.clear}
          onTag={held || benchmarkLocked || !env?.id ? undefined : onTag}
          onBulkMustPass={
            editLocked || !canEditMustPass || showingArchived
              ? undefined
              : bulk.openBulkMustPass
          }
          allMustPass={allSelectedMustPass}
          onBulkValidate={
            editLocked ||
            isBenchmark ||
            !pageData.proofCounts ||
            showingArchived
              ? undefined
              : bulk.openBulkValidate
          }
          validateBlockedReason={bulk.validateBlockedReason}
          onSuite={
            editLocked || !versioningEnabled || !env?.id ? undefined : onSuite
          }
          onArchive={
            editLocked || !pageData.proofCounts || showingArchived
              ? undefined
              : bulk.openBulkArchive
          }
          onPromote={
            editLocked || !canEditMustPass || showingArchived
              ? undefined
              : bulk.openBulkPromote
          }
          onEditInChat={editLocked ? undefined : () => focusBuilderChat()}
          onRun={onStartRun ? handleRunSelected : undefined}
          runBlockedReason={runBlockedReason}
          trials={lockedRepeats ?? trials}
          lockedRepeats={lockedRepeats}
          onTrialsChange={lockedRepeats ? undefined : onTrialsChange}
          composition={env?.composition}
          matching={{
            mode: sel.mode as "include" | "all",
            total: pageData.total,
            pageCount: pageData.pageIds.length,
            onSelectAll: sel.selectAllMatching,
          }}
        />
        {children}
      </Box>
    </Box>
  );
}
