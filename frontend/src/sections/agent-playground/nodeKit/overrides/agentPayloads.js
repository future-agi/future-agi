// agent (subgraph) override: no NodeTemplate, empty config, a referenced
// graph version and input mappings. Moved here unchanged from
// versionPayloadUtils / usePartialNodeUpdate.
import { PORT_DIRECTION } from "../../utils/constants";
import { mapApiPort } from "../ports";

/**
 * Build PATCH payload for agent (subgraph) nodes.
 * Mirrors the shape used by buildVersionPayload in versionPayloadUtils.
 */
function buildPatchPayload(updateData) {
  const patch = {
    ref_graph_version_id: updateData.ref_graph_version_id,
    config: {},
  };

  if (updateData.label) patch.name = updateData.label;

  const ports = updateData.config?.payload?.ports;
  const outputPorts = ports?.filter(
    (p) => p.direction === PORT_DIRECTION.OUTPUT,
  );
  if (outputPorts?.length > 0) patch.ports = outputPorts;

  const inputMappings = updateData.config?.payload?.inputMappings;
  if (inputMappings && inputMappings.length > 0) {
    patch.input_mappings = inputMappings;
  }

  return patch;
}

/** Snapshot (create-version) fields of an agent node. */
function buildSnapshotFields(node) {
  const fields = { config: {} };
  if (node.data?.ref_graph_version_id) {
    fields.ref_graph_version_id = node.data.ref_graph_version_id;
  }
  const mappings = node.data?.config?.payload?.inputMappings;
  if (Array.isArray(mappings) && mappings.length > 0) {
    fields.input_mappings = mappings;
  }
  const outputPorts = (node.data?.ports || []).filter(
    (p) => p.direction === "output",
  );
  if (outputPorts.length > 0) {
    fields.ports = outputPorts.map((port) => ({
      id: port.id || port.temp_id,
      key: port.key,
      display_name: port.display_name,
      direction: port.direction,
      data_schema: port.data_schema || port.dataSchema || {},
      ...(port.ref_port_id && { ref_port_id: port.ref_port_id }),
    }));
  }
  return fields;
}

/** Store `data` (minus label) of an agent node read from the API. */
function parseNodeData(node) {
  const refGraphVersionId =
    node.refGraphVersionId ?? node.ref_graph_version_id ?? "";
  const refGraphId = node.refGraphId ?? node.ref_graph_id ?? "";
  const inputMappings = node.inputMappings || node.input_mappings || [];
  return {
    ports: (node.ports || []).map(mapApiPort),
    versionId: refGraphVersionId,
    graphId: refGraphId,
    config: {
      graphId: refGraphId,
      versionId: refGraphVersionId,
      payload: {
        inputMappings,
      },
    },
    ref_graph_version_id: refGraphVersionId,
  };
}

export const agentPayloads = {
  buildPatchPayload,
  buildSnapshotFields,
  parseNodeData,
};
