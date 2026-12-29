import { PORT_DIRECTION } from "../utils/constants";
import { portNameFromHandle } from "./constants";

/**
 * API port → store port, for every node type. Keeps `metadata` (port labels
 * read from it) and an agent port's `ref_port_id`.
 */
export const mapApiPort = (p) => ({
  id: p.id,
  key: p.key,
  display_name: p.display_name,
  direction: p.direction,
  data_schema: p.data_schema || {},
  required: p.required,
  ...(p.metadata && { metadata: p.metadata }),
  ...(p.ref_port_id && { ref_port_id: p.ref_port_id }),
});

export const outputPortsOf = (ports) =>
  (ports || []).filter((p) => p.direction === PORT_DIRECTION.OUTPUT);

const readPath = (obj, path) =>
  path
    .split(".")
    .reduce(
      (acc, key) =>
        acc && typeof acc === "object" && Object.hasOwn(acc, key)
          ? acc[key]
          : undefined,
      obj,
    );

/**
 * Visible label of a port: `presentation.port_label` (a dotted path on the
 * port, e.g. "metadata.branch_label") when it resolves to plain text, else
 * the port's display_name.
 */
export const portLabel = (port, labelPath) => {
  if (typeof labelPath === "string" && labelPath) {
    const value = readPath(port, labelPath);
    if (typeof value === "string" && value) return value;
    if (typeof value === "number") return String(value);
  }
  return port?.display_name ?? "";
};

/**
 * Edges that still point at an existing port. An edge from a `port:<name>`
 * handle of `nodeId` is dropped once that output port is gone; node-level
 * edges are kept.
 */
export const keepEdgesWithLivePorts = (edges, nodeId, ports) => {
  const names = new Set(outputPortsOf(ports).map((p) => p.display_name));
  return edges.filter((e) => {
    if (e.source !== nodeId) return true;
    const portName = portNameFromHandle(e.sourceHandle);
    return portName === null || names.has(portName);
  });
};
