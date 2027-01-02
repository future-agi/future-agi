import { useCallback } from "react";
import { enqueueSnackbar } from "notistack";
import {
  useAgentPlaygroundStoreShallow,
  useAgentPlaygroundStore,
} from "../../store";
import { addNodeApi } from "src/api/agent-playground/agent-playground";
import logger from "src/utils/logger";
import { API_NODE_TYPES, NODE_TYPES } from "../../utils/constants";
import { useSaveDraftContext } from "../saveDraftContext";
import {
  getPayloadOverride,
  isGenericNodeType,
} from "../../nodeKit/overrides/payloads";
import { usesServerPorts } from "../../nodeKit/overrides/names";
import {
  buildGenericCreateFields,
  portsFromNodeResponse,
} from "../../nodeKit/payloads";
import { getNodeTemplate } from "../../nodeKit/templateStore";
import { nodeErrorText } from "../../nodeKit/errors";
import { normalizePromptOutputPorts } from "../../utils/promptPortUtils";

/**
 * Encapsulates the addNode pattern with optimistic-first approach:
 *
 * 1. addOptimisticNode adds the node to the store immediately (regardless of active/draft).
 * 2. ensureDraft is called — on active versions this POSTs the full snapshot (including
 *    the new node) and resolves "created"; the IDs are remapped in the store automatically.
 * 3. On draft versions, fires the individual addNodeApi call in the background sequentially.
 * 4. Rolls back on any failure.
 */
export default function useAddNodeOptimistic() {
  const { addOptimisticNode, removeOptimisticNode, setSelectedNode } =
    useAgentPlaygroundStoreShallow((state) => ({
      addOptimisticNode: state.addOptimisticNode,
      removeOptimisticNode: state.removeOptimisticNode,
      setSelectedNode: state.setSelectedNode,
    }));
  const { ensureDraft } = useSaveDraftContext();

  const addNode = useCallback(
    async (payload) => {
      // A generic node starts from its template's default_config.
      const isGeneric = isGenericNodeType(payload.type);
      const config =
        isGeneric && payload.config === undefined
          ? getNodeTemplate(payload.type)?.form.default_config
          : payload.config;

      // Always apply optimistic edit first (regardless of active/draft)
      const result = addOptimisticNode(
        payload.type,
        payload.position,
        payload.sourceNodeId,
        payload.node_template_id,
        payload.name,
        config,
      );

      if (!result) return null;

      const { nodeId, edgeId, position, ports, label } = result;
      // The store fills in the node's default config; the caller's own
      // fields (e.g. a seeded prompt) still win.
      const createConfig = { ...result.config, ...config };
      const apiPorts =
        payload.type === NODE_TYPES.LLM_PROMPT
          ? normalizePromptOutputPorts(ports, config)
          : ports;

      // Don't select the node yet — wait until ensureDraft completes
      // to avoid triggering the discard dialog if a drawer is open with dirty form.
      const draftResult = await ensureDraft();

      if (draftResult === false) {
        // POST failed — rollback our optimistic edit
        removeOptimisticNode(nodeId);
        return null;
      }

      if (draftResult === "created") {
        // Node was included in the POST, IDs remapped. Select the remapped node.
        const remappedNode = useAgentPlaygroundStore
          .getState()
          .nodes.find((n) => n.data?.label === label);
        if (remappedNode) setSelectedNode(remappedNode);
        return { nodeId: remappedNode?.id || nodeId, position };
      }

      // Already a draft — fire individual API call.
      // Defer drawer opening until API confirms to prevent 404s on rapid clicks.
      const { currentAgent } = useAgentPlaygroundStore.getState();

      addNodeApi({
        graphId: currentAgent?.id,
        versionId: currentAgent?.version_id,
        data: {
          id: nodeId,
          type:
            payload.type === NODE_TYPES.AGENT
              ? API_NODE_TYPES.SUBGRAPH
              : API_NODE_TYPES.ATOMIC,
          name: label || payload.name || nodeId,
          node_template_id: payload.node_template_id,
          position,
          source_node_id: payload.sourceNodeId,
          ...(payload.sourceNodeId && edgeId && { edge_id: edgeId }),
          // Generic nodes send no ports: the server derives them.
          ...(!isGeneric && { ports: apiPorts }),
          ...getPayloadOverride(payload.type)?.buildCreateFields?.(
            createConfig,
          ),
          ...(isGeneric && buildGenericCreateFields(createConfig)),
        },
      })
        .then((apiResult) => {
          const nodeConnection =
            apiResult?.nodeConnection || apiResult?.node_connection;
          if (edgeId && nodeConnection?.id) {
            useAgentPlaygroundStore
              .getState()
              .updateEdgeId(edgeId, nodeConnection.id);
          }
          // Server-derived ports (generic and conditional nodes) come back here.
          if (usesServerPorts(payload.type)) {
            const serverPorts = portsFromNodeResponse(apiResult);
            if (serverPorts) {
              useAgentPlaygroundStore
                .getState()
                .replaceNodePorts(nodeId, serverPorts);
            }
          }
          // Open drawer only after node exists on backend
          const addedNode = useAgentPlaygroundStore
            .getState()
            .getNodeById(nodeId);
          if (addedNode) setSelectedNode(addedNode);
        })
        .catch((error) => {
          logger.error("[useAddNodeOptimistic] addNodeApi failed", error);
          removeOptimisticNode(nodeId);
          const reason = isGeneric ? nodeErrorText(error) : null;
          enqueueSnackbar(
            reason ? `Failed to add node: ${reason}` : "Failed to add node",
            { variant: "error" },
          );
        });

      return { nodeId, position };
    },
    [addOptimisticNode, removeOptimisticNode, setSelectedNode, ensureDraft],
  );

  return { addNode };
}
