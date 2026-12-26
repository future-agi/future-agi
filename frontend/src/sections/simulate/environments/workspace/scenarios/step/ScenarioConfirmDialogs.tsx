import { useSnackbar } from "notistack";
import { refusalText } from "../../evals/refusalText";
import BulkActionConfirmDialog from "../BulkActionConfirmDialog";
import useScenarioToasts from "./useScenarioToasts";
import type {
  AmendScenarios,
  PendingBulkAction,
  PendingDelete,
} from "./scenariosStep.types";

interface ScenarioConfirmDialogsProps {
  pendingDelete: PendingDelete | null;
  setPendingDelete: (pending: PendingDelete | null) => void;
  pendingBulkAction: PendingBulkAction | null;
  setPendingBulkAction: (pending: PendingBulkAction | null) => void;
  amend: AmendScenarios;
  onDeleted: () => void;
}

// Asks before a delete or a bulk action, then runs it.
export default function ScenarioConfirmDialogs({
  pendingDelete,
  setPendingDelete,
  pendingBulkAction,
  setPendingBulkAction,
  amend,
  onDeleted,
}: ScenarioConfirmDialogsProps) {
  const { enqueueSnackbar } = useSnackbar();
  const { surfaceReceipts } = useScenarioToasts();

  const confirmBulkAction = async () => {
    const action = pendingBulkAction;
    setPendingBulkAction(null);
    if (!action) return;
    try {
      await action.run();
    } catch {
      enqueueSnackbar("Couldn't complete the action. Try again", {
        variant: "error",
      });
    }
  };

  // Run the confirmed delete: resolve the names, then a single amend `drop`.
  const confirmDelete = async () => {
    const pending = pendingDelete;
    setPendingDelete(null);
    if (!pending) return;
    let names: string[];
    try {
      names = await pending.resolve();
    } catch {
      enqueueSnackbar("Couldn't delete. Try again", { variant: "error" });
      return;
    }
    if (!names.length) return;
    amend.mutate(
      { rework: true, changes: [{ op: "drop", scenarios: names }] },
      {
        onSuccess: (data) => {
          onDeleted();
          surfaceReceipts(
            data,
            names.length === 1
              ? "Deleted 1 scenario"
              : `Deleted ${names.length} scenarios`,
          );
        },
        onError: (error) =>
          enqueueSnackbar(refusalText(error, "Couldn't delete. Try again"), {
            variant: "error",
          }),
      },
    );
  };

  return (
    <>
      <BulkActionConfirmDialog
        open={!!pendingDelete}
        onClose={() => setPendingDelete(null)}
        title="Delete scenarios?"
        description={
          pendingDelete?.count === 1
            ? "This scenario will be permanently removed. This can't be undone."
            : `${pendingDelete?.count ?? 0} scenarios will be permanently removed. This can't be undone.`
        }
        confirmLabel={
          pendingDelete?.count && pendingDelete.count > 1
            ? `Delete · ${pendingDelete.count}`
            : "Delete"
        }
        confirmColor="error"
        command={
          pendingDelete?.count
            ? `delete ${pendingDelete.count} selected ${pendingDelete.count === 1 ? "scenario" : "scenarios"}`
            : undefined
        }
        onConfirm={confirmDelete}
      />
      <BulkActionConfirmDialog
        open={!!pendingBulkAction}
        onClose={() => setPendingBulkAction(null)}
        title={pendingBulkAction?.title || ""}
        description={pendingBulkAction?.description || ""}
        confirmLabel={pendingBulkAction?.confirmLabel || "Confirm"}
        confirmColor={pendingBulkAction?.confirmColor || "primary"}
        command={pendingBulkAction?.command}
        onConfirm={confirmBulkAction}
      />
    </>
  );
}
