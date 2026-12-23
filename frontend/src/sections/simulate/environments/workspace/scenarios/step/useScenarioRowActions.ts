import type { Dispatch, SetStateAction } from "react";
import { useSnackbar } from "notistack";
import {
  useArchiveScenario,
  useValidateScenarios,
} from "src/api/simulate-environments/scenariosHooks";
import { LIFECYCLE_COPY, isArchived } from "../scenarios.constants";
import { isRunnable } from "../lifecycleView";
import useScenarioToasts from "./useScenarioToasts";
import type {
  AmendScenarios,
  PendingBulkAction,
  PendingDelete,
  ScenarioRow,
} from "./scenariosStep.types";

// What one row can do from the table's menu, its shield and the scenario drawer.
export default function useScenarioRowActions({
  envId,
  rows,
  editLocked,
  amend,
  setOpenRow,
  setPendingDelete,
  setPendingBulkAction,
}: {
  envId: string;
  rows: ScenarioRow[];
  editLocked: boolean;
  amend: AmendScenarios;
  setOpenRow: Dispatch<SetStateAction<ScenarioRow | null>>;
  setPendingDelete: (pending: PendingDelete) => void;
  setPendingBulkAction: (pending: PendingBulkAction) => void;
}) {
  const { enqueueSnackbar } = useSnackbar();
  const { surfaceReceipts, surfaceValidationOutcome } = useScenarioToasts();
  const validateMutation = useValidateScenarios(envId);
  const archiveMutation = useArchiveScenario(envId);

  // Row trash → confirm, then drop that one scenario by name.
  const removeScenario = (id: string) => {
    const name = rows.find((r) => r.id === id)?.name;
    if (!name) return;
    setPendingDelete({ count: 1, resolve: async () => [name] });
  };

  const toggleRowMustPass = (row: ScenarioRow) => {
    if (!row?.name || editLocked || isArchived(row)) return;
    const nextMustPass = !row.critical;
    amend.mutate(
      {
        rework: false,
        changes: [
          {
            op: "set_field",
            scenario: row.name,
            field: "must_pass",
            value: nextMustPass,
          },
        ],
      },
      {
        onSuccess: (data) => {
          surfaceReceipts(
            data,
            nextMustPass ? "Marked as must-pass" : "Removed must-pass",
          );
          const refused = (data?.receipts || []).some(
            (receipt) => receipt.outcome === "refused",
          );
          if (!refused) {
            setOpenRow((prev) =>
              prev && prev.id === row.id
                ? {
                    ...prev,
                    critical: nextMustPass,
                    lifecycle: prev.lifecycle
                      ? { ...prev.lifecycle, must_pass: nextMustPass }
                      : prev.lifecycle,
                  }
                : prev,
            );
          }
        },
        onError: () =>
          enqueueSnackbar("Couldn't update must-pass. Try again", {
            variant: "error",
          }),
      },
    );
  };

  const validateSingleRow = async (row: ScenarioRow) => {
    if (!envId || !row?.scenarioKey) return;
    try {
      const response = await validateMutation.mutateAsync({
        keys: [row.scenarioKey],
      });
      surfaceValidationOutcome(response, 1);
    } catch {
      enqueueSnackbar(LIFECYCLE_COPY.validate.startFailed, {
        variant: "error",
      });
    }
  };

  const runSingleArchive = async (row: ScenarioRow, restore: boolean) => {
    if (!envId || !row?.scenarioKey) return;
    try {
      const result = await archiveMutation.mutateAsync({
        key: row.scenarioKey,
        restore,
      });
      setOpenRow((prev) =>
        prev && prev.id === row.id && result?.lifecycle
          ? { ...prev, lifecycle: result.lifecycle }
          : prev,
      );
      const held = restore && result?.live && !isRunnable(result.lifecycle);
      let message = LIFECYCLE_COPY.archive.archived;
      if (restore) {
        message = result?.live
          ? LIFECYCLE_COPY.archive.restoredLive
          : LIFECYCLE_COPY.archive.restoredDraft;
      }
      if (held) message = LIFECYCLE_COPY.archive.restoredHeld;
      enqueueSnackbar(message, { variant: held ? "warning" : "success" });
    } catch {
      enqueueSnackbar(
        restore
          ? LIFECYCLE_COPY.archive.restoreFailed
          : LIFECYCLE_COPY.archive.archiveFailed,
        { variant: "error" },
      );
    }
  };

  const archiveRowAction = (row: ScenarioRow) => {
    if (!envId || !row?.scenarioKey) return;
    if (isArchived(row)) {
      void runSingleArchive(row, true);
      return;
    }
    setPendingBulkAction({
      title: LIFECYCLE_COPY.archive.title,
      description: LIFECYCLE_COPY.archive.body,
      confirmLabel: LIFECYCLE_COPY.archive.action,
      confirmColor: "error",
      command: `archive scenario ${row.scenarioKey}`,
      run: () => runSingleArchive(row, false),
    });
  };

  return {
    removeScenario,
    toggleRowMustPass,
    validateSingleRow,
    archiveRowAction,
  };
}
