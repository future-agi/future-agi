import { useCallback } from "react";
import { useUpdateNode } from "src/api/agent-playground/agent-playground";
import { useAgentPlaygroundStore } from "../../store";
import { getPayloadOverride } from "../../nodeKit/overrides/payloads";
import { buildGenericPatchPayload } from "../../nodeKit/payloads";

/**
 * Wraps the partial update API.
 * Transforms store-shaped nodeUpdate into contract-shaped PATCH payload:
 * llm_prompt, agent and http_request through their override (prompt_template /
 * ref_graph_version_id), every other node as `{name?, config}`.
 */
export default function usePartialNodeUpdate() {
  const { mutateAsync, isPending } = useUpdateNode();

  const partialUpdate = useCallback(
    async (nodeId, updateData) => {
      const state = useAgentPlaygroundStore.getState();
      const node = state.getNodeById(nodeId);
      const graphId = state.currentAgent?.id;
      const versionId = state.currentAgent?.version_id;
      const override = getPayloadOverride(node?.type);
      const apiPayload = override
        ? override.buildPatchPayload(updateData, node)
        : buildGenericPatchPayload(updateData);

      return mutateAsync({ graphId, versionId, nodeId, data: apiPayload });
    },
    [mutateAsync],
  );

  return { partialUpdate, isPending };
}
