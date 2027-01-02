/**
 * Hook for managing workflow execution with visual states
 */
import { useCallback, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import {
  useAgentPlaygroundStoreShallow,
  useWorkflowRunStoreShallow,
  useGlobalVariablesDrawerStoreShallow,
} from "../store";
import { WORKFLOW_STATE } from "../utils/workflowExecution";
import { validateGraphForSave } from "../utils/workflowValidation";
import { VERSION_STATUS } from "../utils/constants";
import { enqueueSnackbar } from "src/components/snackbar";
import {
  fetchGraphDataset,
  useExecuteDataset,
} from "../../../api/agent-playground/agent-playground";
import { useActivateVersion } from "../../../api/agent-playground/versions";

// The most rows the dataset endpoint returns at once.
const ROWS_PAGE_SIZE = 100;

const isBlank = (value) => value == null || String(value).trim() === "";

/**
 * First dataset row with an empty variable, or null. A run executes every
 * row, so every page is read.
 * @returns {Promise<{id: string, number: number, params: object}|null>}
 */
async function findIncompleteRow(graphId, versionId) {
  let page = 1;
  while (page) {
    const params = { page_number: page, page_size: ROWS_PAGE_SIZE };
    const dataset = await fetchGraphDataset(graphId, versionId, params);
    const index = (dataset?.rows ?? []).findIndex((row) =>
      row.cells?.some((cell) => isBlank(cell.value)),
    );
    if (index !== -1) {
      return {
        id: dataset.rows[index].id,
        number: (page - 1) * ROWS_PAGE_SIZE + index + 1,
        params,
      };
    }
    page = dataset?.metadata?.next_page;
  }
  return null;
}

export default function useWorkflowExecution() {
  const { agentId } = useParams();
  const [searchParams] = useSearchParams();
  const graphId = agentId;
  const versionId = searchParams.get("version");

  const {
    nodes,
    edges,
    versionStatus,
    maxConcurrentNodes,
    versionName,
    updateVersion,
    setValidationErrorNodeIds,
    clearValidationErrors,
    clearAllExecutionStates,
  } = useAgentPlaygroundStoreShallow((state) => ({
    nodes: state.nodes,
    edges: state.edges,
    versionStatus: state.currentAgent?.version_status,
    maxConcurrentNodes: state.currentAgent?.max_concurrent_nodes,
    versionName: state.currentAgent?.version_name,
    updateVersion: state.updateVersion,
    setValidationErrorNodeIds: state.setValidationErrorNodeIds,
    clearValidationErrors: state.clearValidationErrors,
    clearAllExecutionStates: state.clearAllExecutionStates,
  }));

  const {
    workflowState,
    startRun,
    stopRun,
    failRun,
    startPolling,
    setRunInactiveDialogOpen,
  } = useWorkflowRunStoreShallow((state) => ({
    workflowState: state.workflowState,
    startRun: state.startRun,
    stopRun: state.stopRun,
    failRun: state.failRun,
    startPolling: state.startPolling,
    setRunInactiveDialogOpen: state.setRunInactiveDialogOpen,
  }));

  const { setOpen: setDrawerOpen, setPendingRun } =
    useGlobalVariablesDrawerStoreShallow((state) => ({
      setOpen: state.setOpen,
      setPendingRun: state.setPendingRun,
    }));

  const { mutateAsync: executeDataset } = useExecuteDataset();
  const { mutateAsync: activateVersion } = useActivateVersion();

  const isRunning = workflowState === WORKFLOW_STATE.RUNNING;
  const [isInitiating, setIsInitiating] = useState(false);

  const runWorkflow = useCallback(
    async ({ activateInactive = false } = {}) => {
      // Clear previous states
      clearValidationErrors();
      clearAllExecutionStates();
      setIsInitiating(true);

      // Validate graph (cycle detection + type-specific node checks) before running
      const result = validateGraphForSave(nodes, edges);
      if (!result.valid) {
        if (result.invalidNodeIds.length > 0) {
          setValidationErrorNodeIds(result.invalidNodeIds);
        }
        const message = result.hasCycle
          ? result.errors[0].message
          : result.invalidNodeIds.length === 1
            ? "Node not configured"
            : `${result.invalidNodeIds.length} nodes are not configured`;
        enqueueSnackbar(message, { variant: "error" });
        setIsInitiating(false);
        return;
      }

      // Validate variables — fresh API call, bypass cache
      try {
        const incompleteRow = await findIncompleteRow(graphId, versionId);
        if (incompleteRow) {
          // Open the variables drawer on that row and queue run after save
          setPendingRun(true);
          setDrawerOpen(true, incompleteRow);
          enqueueSnackbar(
            incompleteRow.number === 1
              ? "Fill in all variables before running"
              : `Fill in all variables in row ${incompleteRow.number} before running`,
            { variant: "warning" },
          );
          setIsInitiating(false);
          return;
        }
      } catch {
        enqueueSnackbar("Failed to validate variables", { variant: "error" });
        setIsInitiating(false);
        return;
      }

      // The server runs only the active version, so an inactive one has to be
      // made active first. That replaces the active version (it would undo a
      // rollback), so it is asked for: RunInactiveVersionDialog.
      if (versionId && versionStatus === VERSION_STATUS.INACTIVE) {
        if (!activateInactive) {
          setRunInactiveDialogOpen(true);
          setIsInitiating(false);
          return;
        }
        try {
          await activateVersion({ graphId, versionId });
          updateVersion(
            versionId,
            String(versionName ?? "").replace(/^Version\s+/i, ""),
            { version_status: VERSION_STATUS.ACTIVE },
          );
        } catch {
          enqueueSnackbar("Failed to restore version", { variant: "error" });
          setIsInitiating(false);
          return;
        }
      }

      // Reset previous run state and start execution via real API
      startRun();
      setIsInitiating(false);
      try {
        const res = await executeDataset({
          graphId,
          maxConcurrentNodes,
        });
        const executionIds = res.data?.result?.execution_ids;
        if (executionIds?.[0]) {
          startPolling(executionIds[0]);
        } else {
          throw new Error("No execution IDs returned");
        }
      } catch (error) {
        const errorMessage =
          error?.response?.data?.result ||
          error?.message ||
          "Workflow execution failed";
        failRun(errorMessage);
        enqueueSnackbar(errorMessage, { variant: "error" });
      }
    },
    [
      nodes,
      edges,
      graphId,
      versionId,
      versionStatus,
      maxConcurrentNodes,
      clearValidationErrors,
      clearAllExecutionStates,
      setValidationErrorNodeIds,
      startRun,
      failRun,
      startPolling,
      executeDataset,
      activateVersion,
      setPendingRun,
      setDrawerOpen,
      setRunInactiveDialogOpen,
      updateVersion,
      versionName,
    ],
  );

  const stopWorkflow = useCallback(() => {
    clearAllExecutionStates();
    stopRun();
    enqueueSnackbar(
      "Exited workflow. It will continue running in the background.",
      { variant: "info" },
    );
  }, [clearAllExecutionStates, stopRun]);

  return {
    runWorkflow,
    stopWorkflow,
    isRunning,
    isInitiating,
    workflowState,
  };
}
