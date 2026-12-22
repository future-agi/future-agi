import { startTransition, useCallback, useState } from "react";
import { useFormContext } from "react-hook-form";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { validateValue } from "src/sections/common/Values/schemaValidate";
import { useAgentPlaygroundStore } from "../store";
import usePartialNodeUpdate from "../AgentBuilder/hooks/usePartialNodeUpdate";
import { useSaveDraftContext } from "../AgentBuilder/saveDraftContext";
import { configFromNodeResponse, portsFromNodeResponse } from "./payloads";
import { outputPortsOf } from "./ports";
import {
  nodeErrorText,
  issuePathToFieldName,
  splitConfigErrors,
} from "./errors";

// Fields the form registered but never set read back as `undefined`; they
// are absent from the config (as JSON would drop them).
const withoutUndefined = (value) => {
  if (Array.isArray(value)) return value.map(withoutUndefined);
  if (value && typeof value === "object")
    return Object.fromEntries(
      Object.entries(value)
        .filter(([, v]) => v !== undefined)
        .map(([k, v]) => [k, withoutUndefined(v)]),
    );
  return value;
};

/** Put validator/server issues on the form; returns the unmapped messages. */
const applyIssues = (issues, setError) => {
  const unmapped = [];
  issues.forEach(({ path, message }) => {
    const field = issuePathToFieldName(path);
    if (field && field !== "config") setError(field, { message });
    else
      unmapped.push(path && path !== "value" ? `${path}: ${message}` : message);
  });
  return unmapped;
};

/**
 * Save a generic node: validate `config` against the template schema, PATCH
 * `{name?, config}` (or let ensureDraft snapshot it), then replace the node's
 * ports from the response. A backend 400 is mapped onto fields by path; the
 * rest is returned as `formErrors` for the top of the form.
 */
export default function useGenericNodeSave({ nodeId, configSchema }) {
  const { handleSubmit, getValues, setError, clearErrors } = useFormContext();
  const queryClient = useQueryClient();
  const { ensureDraft } = useSaveDraftContext();
  const { partialUpdate, isPending } = usePartialNodeUpdate();
  const [formErrors, setFormErrors] = useState([]);

  const save = useCallback(async () => {
    setFormErrors([]);
    clearErrors("config");
    const store = useAgentPlaygroundStore.getState();
    const config = withoutUndefined(getValues("config") ?? {});
    const name = getValues("name");

    if (store.nodes.some((n) => n.id !== nodeId && n.data?.label === name)) {
      setError("name", { message: "A node with this name already exists" });
      return false;
    }

    const issues = validateValue(config, configSchema, [], {
      strictKeywords: true,
    });
    if (issues.length) {
      setFormErrors(applyIssues(issues, setError));
      return false;
    }

    const node = store.nodes.find((n) => n.id === nodeId);
    const oldLabel = node?.data?.label || nodeId;
    const update = { label: name || oldLabel, config };
    const snapshot = {
      nodes: [...store.nodes],
      edges: [...store.edges],
      selectedNode: store.selectedNode,
    };
    store.clearValidationErrorNode?.(nodeId);
    store.updateNodeData(nodeId, update);

    const draftResult = await ensureDraft({ skipDirtyCheck: true });
    if (draftResult === false) {
      useAgentPlaygroundStore.getState().restoreGraphSnapshot(snapshot);
      return false;
    }

    if (draftResult !== "created") {
      let response;
      try {
        response = await partialUpdate(nodeId, update);
      } catch (error) {
        useAgentPlaygroundStore.getState().restoreGraphSnapshot(snapshot);
        const text = nodeErrorText(error);
        const { fields, general } = splitConfigErrors(text, configSchema);
        const unmapped = [...applyIssues(fields, setError), ...general];
        setFormErrors(unmapped);
        enqueueSnackbar(text || "Failed to save step", { variant: "error" });
        return false;
      }
      const ports = portsFromNodeResponse(response);
      if (ports)
        useAgentPlaygroundStore.getState().replaceNodePorts(nodeId, ports);
      const savedConfig = configFromNodeResponse(response);
      if (savedConfig)
        useAgentPlaygroundStore
          .getState()
          .updateNodeData(nodeId, { config: savedConfig });
    }

    if (update.label !== oldLabel) {
      const outputs = outputPortsOf(
        useAgentPlaygroundStore.getState().getNodeById(nodeId)?.data?.ports,
      );
      startTransition(() => {
        outputs.forEach((p) =>
          useAgentPlaygroundStore
            .getState()
            .propagateVariableRename(
              nodeId,
              oldLabel,
              update.label,
              p.display_name,
              p.display_name,
            ),
        );
      });
    }

    // Ports (and so the variables downstream nodes can map) may have changed.
    queryClient.invalidateQueries({
      queryKey: ["agent-playground", "possible-edge-mappings"],
    });
    queryClient.invalidateQueries({
      queryKey: ["agent-playground", "node-detail"],
    });
    enqueueSnackbar("Step saved", { variant: "success" });
    useAgentPlaygroundStore.getState().clearSelectedNode();
    return true;
  }, [
    clearErrors,
    configSchema,
    ensureDraft,
    getValues,
    nodeId,
    partialUpdate,
    queryClient,
    setError,
  ]);

  return {
    onSave: handleSubmit(save),
    save,
    isPending,
    formErrors,
  };
}
