// Payloads of generic (config-driven) nodes. The client never sends their
// ports: the server derives them from `config`.
import { mapApiPort } from "./ports";
import { portHandleId, portNameFromHandle } from "./constants";

/** A node config as a plain object; anything else is an empty config. */
export const plainConfig = (config) =>
  config && typeof config === "object" && !Array.isArray(config) ? config : {};

const configOf = (node) => plainConfig(node?.data?.config);

/** Snapshot (create-version) fields of a generic node: no ports. */
export const buildGenericSnapshotFields = (node) => ({
  node_template_id: node.data?.node_template_id || null,
  config: configOf(node),
});

/** Store `data` (minus label) of a generic node read from the API. */
export const parseGenericNodeData = (node) => ({
  ports: (node.ports || []).map(mapApiPort),
  node_template_id: node.nodeTemplateId ?? node.node_template_id ?? null,
  config:
    node.config &&
    typeof node.config === "object" &&
    !Array.isArray(node.config)
      ? node.config
      : {},
});

/** Extra POST /nodes/ fields of a new generic node. */
export const buildGenericCreateFields = (config) => ({
  config: config && typeof config === "object" ? config : {},
});

/** PATCH body of a generic node: `{name?, config}`. */
export const buildGenericPatchPayload = (updateData) => ({
  ...(updateData?.label && { name: updateData.label }),
  config:
    updateData?.config && typeof updateData.config === "object"
      ? updateData.config
      : {},
});

/** Connection fields for an edge drawn from a per-port handle. */
export const connectionPortFields = (sourceHandle) => {
  const portName = portNameFromHandle(sourceHandle);
  return portName === null ? {} : { source_port_name: portName };
};

/** React Flow `sourceHandle` of an API connection bound to a port. */
export const edgeHandleFromConnection = (nc) => {
  const portName = nc?.sourcePortName ?? nc?.source_port_name;
  return typeof portName === "string" && portName
    ? { sourceHandle: portHandleId(portName) }
    : {};
};

/** Store ports from a node API response (POST, PATCH or version detail). */
export const portsFromNodeResponse = (apiNode) =>
  Array.isArray(apiNode?.ports) ? apiNode.ports.map(mapApiPort) : null;

/** Stored config from a node API response; the server may fill it in (eval
 * steps pin a version on save). */
export const configFromNodeResponse = (apiNode) =>
  apiNode?.config &&
  typeof apiNode.config === "object" &&
  !Array.isArray(apiNode.config)
    ? apiNode.config
    : null;
