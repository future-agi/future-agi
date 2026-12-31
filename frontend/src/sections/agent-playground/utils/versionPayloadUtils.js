import { NODE_TYPES, API_NODE_TYPES, VERSION_STATUS } from "./constants";
import { getPayloadOverride } from "../nodeKit/overrides/payloads";
import {
  buildGenericSnapshotFields,
  parseGenericNodeData,
  connectionPortFields,
  edgeHandleFromConnection,
} from "../nodeKit/payloads";
import { nodeTypeOfApiNode } from "../nodeKit/constants";

function isValidNodePosition(position) {
  return (
    position !== null &&
    typeof position === "object" &&
    !Array.isArray(position) &&
    typeof position.x === "number" &&
    Number.isFinite(position.x) &&
    typeof position.y === "number" &&
    Number.isFinite(position.y)
  );
}

/**
 * Coerce non-conforming legacy or transient node positions to a safe fallback.
 */
export function sanitizeNodePosition(position, fallback = {}) {
  return isValidNodePosition(position) ? position : fallback;
}

/**
 * The ports of a code step as they were read, inputs included: its author named
 * them, and the server neither derives them nor stores them anywhere else.
 */
function codeStepPorts(ports) {
  return (ports || []).map((port) => ({
    id: port.id,
    key: port.key,
    display_name: port.display_name,
    direction: port.direction,
    data_schema: port.data_schema || {},
    required: port.required ?? true,
    default_value: port.default_value ?? null,
    metadata: port.metadata || {},
  }));
}

/**
 * Build the POST payload for creating a new version.
 * Nodes carry their frontend-generated UUID as `id`,
 * and node_connections reference nodes via source_node_id / target_node_id.
 *
 * @param {Array} nodes - XYFlow nodes from Zustand store
 * @param {Array} edges - XYFlow edges from Zustand store
 * @param {Object} [options] - Optional overrides
 * @param {string} [options.status] - Version status ("draft" or "active")
 * @param {string} [options.commitMessage] - Commit message (for publishing)
 * @returns {{ status: string, nodes: Array, node_connections: Array }}
 */
export function buildVersionPayload(nodes = [], edges = [], options = {}) {
  const apiNodes = nodes.map((node) => {
    const isSubgraph = node.type === NODE_TYPES.AGENT;

    const apiNode = {
      id: node.id,
      type: isSubgraph ? API_NODE_TYPES.SUBGRAPH : API_NODE_TYPES.ATOMIC,
      name: node.data?.label || node.id,
      position: sanitizeNodePosition(node.position, {}),
    };

    // llm_prompt and agent build their own fields (override registry); every
    // other atomic node sends its template id and raw `config`.
    const override = getPayloadOverride(node.type);
    Object.assign(
      apiNode,
      override
        ? override.buildSnapshotFields(node)
        : buildGenericSnapshotFields(node),
    );
    if (node.type === NODE_TYPES.CODE_EXECUTION) {
      apiNode.ports = codeStepPorts(node.data?.ports);
    }

    return apiNode;
  });

  // Node-to-node connections — reference nodes by id
  const apiNodeConnections = edges.map((e) => ({
    source_node_id: e.source,
    target_node_id: e.target,
    ...connectionPortFields(e.sourceHandle),
  }));

  return {
    status: options.status || VERSION_STATUS.DRAFT,
    ...(options.commitMessage && { commit_message: options.commitMessage }),
    nodes: apiNodes,
    node_connections: apiNodeConnections,
  };
}

/**
 * Builds a payload for creating a new draft from an active version.
 * All existing node IDs are remapped to fresh UUIDs (each version owns its node IDs).
 *
 * @param {Array} nodes - XYFlow nodes from the current store (active version)
 * @param {Array} edges - XYFlow edges from the current store
 * @param {Function} [transformFn] - Optional: ({ nodes, edges, idMap }) => ({ nodes, edges })
 *   Receives nodes/edges with new IDs already applied + the old→new ID mapping.
 *   Return the final nodes/edges to include in the payload.
 * @returns {{ status: string, nodes: Array, node_connections: Array }}
 */
export function buildDraftCreationPayload(nodes = [], edges = [], transformFn) {
  // Generate a fresh UUID for every existing node
  const idMap = {};
  nodes.forEach((n) => {
    idMap[n.id] = crypto.randomUUID();
  });

  // Remap all existing nodes to new IDs
  const remappedNodes = nodes.map((n) => ({ ...n, id: idMap[n.id] }));

  // Remap all edges to use the new node IDs
  const remappedEdges = edges.map((e) => ({
    ...e,
    source: idMap[e.source] ?? e.source,
    target: idMap[e.target] ?? e.target,
  }));

  // Let the caller apply their specific mutation on top of remapped data
  const { nodes: finalNodes, edges: finalEdges } = transformFn
    ? transformFn({ nodes: remappedNodes, edges: remappedEdges, idMap })
    : { nodes: remappedNodes, edges: remappedEdges };

  return buildVersionPayload(finalNodes, finalEdges);
}

/**
 * Parse API version response into XYFlow nodes and edges.
 * Real API responses use snake_case, while some client-shaped fixtures/cache
 * entries still use camelCase.
 *
 * @param {Object} apiData - API version detail response (result object)
 * @returns {{ nodes: Array, edges: Array }}
 */
export function parseVersionResponse(apiData) {
  if (!apiData?.nodes?.length) {
    return { nodes: [], edges: [] };
  }

  // Map API nodes → XYFlow nodes
  const xyNodes = apiData.nodes.map((node) => {
    const nodeType = nodeTypeOfApiNode(node);
    const override = getPayloadOverride(nodeType);

    return {
      id: node.id,
      type: nodeType,
      position: sanitizeNodePosition(node.position, { x: 0, y: 0 }),
      data: {
        label: node.name || node.id,
        ...(override
          ? override.parseNodeData(node)
          : parseGenericNodeData(node)),
        ...(nodeType === NODE_TYPES.CODE_EXECUTION && {
          ports: codeStepPorts(node.ports),
        }),
      },
    };
  });

  // Node connections → React Flow edges (id, source, target)
  const nodeConnections =
    apiData.nodeConnections || apiData.node_connections || [];
  const xyEdges = nodeConnections
    .map((nc) => {
      const sourceNodeId = nc.sourceNodeId || nc.source_node_id;
      const targetNodeId = nc.targetNodeId || nc.target_node_id;
      if (!sourceNodeId || !targetNodeId) return null;
      return {
        id: nc.id || `${sourceNodeId}-${targetNodeId}`,
        source: sourceNodeId,
        target: targetNodeId,
        ...edgeHandleFromConnection(nc),
      };
    })
    .filter(Boolean);

  return { nodes: xyNodes, edges: xyEdges };
}
