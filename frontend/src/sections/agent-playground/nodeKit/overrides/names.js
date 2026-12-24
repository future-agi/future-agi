// Node types with an override entry. Dependency-free so any module (store,
// payload utils, form defaults) can ask "is this a generic node?".
import { NODE_TYPES } from "../../utils/constants";

const OVERRIDE_TYPES = Object.freeze([
  NODE_TYPES.LLM_PROMPT,
  NODE_TYPES.AGENT,
  NODE_TYPES.HTTP_REQUEST,
  NODE_TYPES.CODE_EXECUTION,
  NODE_TYPES.CONDITIONAL,
]);

export const isOverrideType = (type) => OVERRIDE_TYPES.includes(type);

/** True for node types edited through `config` with server-derived ports. */
export const isGenericNodeType = (type) =>
  typeof type === "string" && !!type && !isOverrideType(type);

// Override nodes whose ports the server derives from `config`.
const SERVER_PORT_OVERRIDES = Object.freeze([NODE_TYPES.CONDITIONAL]);

/** True when the server owns the node's ports: take them from its response. */
export const usesServerPorts = (type) =>
  isGenericNodeType(type) || SERVER_PORT_OVERRIDES.includes(type);
