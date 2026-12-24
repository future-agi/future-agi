// Payload facet of the override registry: how an override node is created,
// patched, snapshotted and read back. Kept free of React components so the
// store and payload builders can import it.
import { NODE_TYPES } from "../../utils/constants";
import { llmPromptPayloads } from "./llmPromptPayloads";
import { agentPayloads } from "./agentPayloads";
import { httpRequestPayloads } from "./httpRequestPayloads";

const PAYLOAD_OVERRIDES = {
  [NODE_TYPES.LLM_PROMPT]: llmPromptPayloads,
  [NODE_TYPES.AGENT]: agentPayloads,
  [NODE_TYPES.HTTP_REQUEST]: httpRequestPayloads,
  // Hand-written config nodes: config plus client-sent output ports, as http.
  [NODE_TYPES.CODE_EXECUTION]: httpRequestPayloads,
  [NODE_TYPES.CONDITIONAL]: httpRequestPayloads,
};

/** Payload hooks for `type`, or null for a generic (config-driven) node. */
export const getPayloadOverride = (type) =>
  Object.prototype.hasOwnProperty.call(PAYLOAD_OVERRIDES, type)
    ? PAYLOAD_OVERRIDES[type]
    : null;

export { isGenericNodeType } from "./names";
