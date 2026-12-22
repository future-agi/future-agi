import { useCallback, useRef, useState } from "react";
import { useReactFlow } from "@xyflow/react";
import { enqueueSnackbar } from "notistack";
import {
  useAgentPlaygroundStore,
  useAgentPlaygroundStoreShallow,
} from "../../../store";
import { NODE_X_GAP, NODE_X_OFFSET } from "../../../utils/constants";
import useAddNodeOptimistic from "../../hooks/useAddNodeOptimistic";
import { useSaveDraftContext } from "../../saveDraftContext";
import { deleteNodeApi } from "src/api/agent-playground/agent-playground";

export default function useBaseNodeActions({
  id,
  preview,
  isWorkflowRunning,
  setSelectedNode,
  deleteNode,
}) {
  const { ensureDraft } = useSaveDraftContext();
  const { setCenter, getZoom, getNode } = useReactFlow();
  const setGraphData = useAgentPlaygroundStoreShallow(
    (state) => state.setGraphData,
  );
  const { addNode } = useAddNodeOptimistic();
  const [popperOpen, setPopperOpen] = useState(false);
  const addButtonRef = useRef(null);

  const handleNodeClick = useCallback(() => {
    if (preview || isWorkflowRunning) return;
    const node = getNode(id);
    if (node) {
      setSelectedNode(node);
    }
  }, [id, preview, isWorkflowRunning, getNode, setSelectedNode]);

  const handleAddClick = useCallback(
    (e) => {
      if (preview || isWorkflowRunning) return;
      e.stopPropagation();
      setPopperOpen(true);
    },
    [preview, isWorkflowRunning],
  );

  const handlePopperClose = useCallback(() => {
    setPopperOpen(false);
  }, []);

  const handleNodeSelect = useCallback(
    async (nodeType, nodeTemplateId, initialConfig) => {
      if (preview || isWorkflowRunning) return;
      const currentNode = getNode(id);
      if (!currentNode) {
        // Only reachable from a *deferred* Agent insert (TH-4549 setup dialog):
        // this node was deleted while the dialog was open. Never attach a new
        // node to a source that no longer exists (PRD R-13).
        enqueueSnackbar(
          "The node this Agent node was going to attach to no longer exists. Choose a new target.",
          { variant: "warning" },
        );
        setPopperOpen(false);
        return;
      }
      // Wider cards (React Flow's measured width) push the next node out.
      const cardWidth = currentNode.measured?.width ?? 0;
      const xOffset = Math.max(NODE_X_OFFSET, cardWidth + NODE_X_GAP);
      const position = {
        x: currentNode.position.x + xOffset,
        y: currentNode.position.y,
      };

      const added = await addNode({
        type: nodeType,
        position,
        sourceNodeId: id,
        node_template_id: nodeTemplateId,
        name: initialConfig?.name,
        config: initialConfig,
      });

      if (added && position) {
        setCenter(position.x + 300, position.y, {
          duration: 800,
          zoom: getZoom(),
        });
      }

      setPopperOpen(false);
    },
    [id, preview, isWorkflowRunning, getNode, addNode, setCenter, getZoom],
  );

  const handleDeleteClick = useCallback(
    async (e) => {
      if (preview || isWorkflowRunning) return;
      e.stopPropagation();

      // Always apply optimistic deletion first
      const { nodes, edges } = useAgentPlaygroundStore.getState();
      deleteNode(id);

      const draftResult = await ensureDraft({ skipDirtyCheck: true });

      if (draftResult === false) {
        // Rollback
        setGraphData(nodes, edges);
        return;
      }

      if (draftResult === "created") {
        // Deletion included in POST. Done!
        return;
      }

      // Already a draft — fire individual DELETE
      const { currentAgent } = useAgentPlaygroundStore.getState();
      try {
        await deleteNodeApi({
          graphId: currentAgent?.id,
          versionId: currentAgent?.version_id,
          nodeId: id,
        });
      } catch {
        setGraphData(nodes, edges);
        enqueueSnackbar("Failed to delete node", { variant: "error" });
      }
    },
    [id, preview, isWorkflowRunning, deleteNode, setGraphData, ensureDraft],
  );

  return {
    handleNodeClick,
    handleAddClick,
    handlePopperClose,
    handleNodeSelect,
    handleDeleteClick,
    popperOpen,
    addButtonRef,
  };
}
