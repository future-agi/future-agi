// http_request override: settings live in `config` (sent like a generic
// node's), input ports come from the config's {{variables}} on the server,
// output ports are sent by the client.
import { PORT_DIRECTION } from "../../utils/constants";
import {
  buildGenericCreateFields,
  buildGenericPatchPayload,
  buildGenericSnapshotFields,
  parseGenericNodeData,
} from "../payloads";

/** Snapshot (create-version) fields: the generic ones plus output ports. */
function buildSnapshotFields(node) {
  const fields = buildGenericSnapshotFields(node);
  const outputPorts = (node.data?.ports || []).filter(
    (p) => p.direction === PORT_DIRECTION.OUTPUT,
  );
  if (outputPorts.length > 0) {
    fields.ports = outputPorts.map((port) => ({
      id: port.id || port.temp_id,
      key: port.key,
      display_name: port.display_name,
      direction: port.direction,
      data_schema: port.data_schema || {},
      ...(port.ref_port_id && { ref_port_id: port.ref_port_id }),
    }));
  }
  return fields;
}

export const httpRequestPayloads = {
  buildCreateFields: buildGenericCreateFields,
  buildPatchPayload: buildGenericPatchPayload,
  buildSnapshotFields,
  parseNodeData: parseGenericNodeData,
};
