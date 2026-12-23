// Handle ids and node kinds shared by the canvas, payloads and the store.
import { API_NODE_TYPES, NODE_TYPES } from "../utils/constants";

export const INPUT_HANDLE = "input";
export const OUTPUT_HANDLE = "output";
const PORT_HANDLE_PREFIX = "port:";

export const OUTPUT_HANDLES = { SINGLE: "single", PER_PORT: "per_port" };

/** Canvas type of a node the API names no template for: shown as unavailable. */
export const UNKNOWN_NODE_TYPE = "unknown";

/**
 * Node type of an API node (builder canvas and run graph): subgraph → agent
 * (it has no template), atomic → its `node_template_name`. Anything else is
 * unknown and renders as unavailable.
 */
export const nodeTypeOfApiNode = (apiNode) => {
  if (apiNode?.type === API_NODE_TYPES.SUBGRAPH) return NODE_TYPES.AGENT;
  if (apiNode?.type === API_NODE_TYPES.ATOMIC && apiNode.node_template_name) {
    return apiNode.node_template_name;
  }
  return UNKNOWN_NODE_TYPE;
};

/** Source handle id of one output port (stable across snapshots). */
export const portHandleId = (portName) => `${PORT_HANDLE_PREFIX}${portName}`;

/** The port name a source handle names, or null for node-level handles. */
export const portNameFromHandle = (handleId) =>
  typeof handleId === "string" && handleId.startsWith(PORT_HANDLE_PREFIX)
    ? handleId.slice(PORT_HANDLE_PREFIX.length)
    : null;
