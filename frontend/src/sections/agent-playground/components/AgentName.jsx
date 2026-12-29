import React, { useRef } from "react";
import { useForm } from "react-hook-form";
import { useQueryClient } from "@tanstack/react-query";
import EditableText from "src/components/editable-text/EditableText";
import PropTypes from "prop-types";
import { useUpdateGraph } from "../../../api/agent-playground/agent-playground";
import {
  useAgentPlaygroundStore,
  useAgentPlaygroundStoreShallow,
} from "../store";
import useCanEditAgent from "../hooks/useCanEditAgent";

export default function AgentName({ currentAgent }) {
  const queryClient = useQueryClient();
  const { canEditAgent } = useCanEditAgent();
  const { control, reset, handleSubmit } = useForm({
    defaultValues: {
      name: currentAgent?.name,
    },
  });
  const { mutate: updateGraph } = useUpdateGraph();
  const setCurrentAgent = useAgentPlaygroundStoreShallow((s) => {
    return s.setCurrentAgent;
  });
  const renameStateRef = useRef({
    agentId: currentAgent?.id,
    confirmedName: currentAgent?.name,
    inFlight: 0,
    latestRequestId: 0,
    latestConfirmedRequestId: 0,
  });

  const onSubmit = (data) => {
    const newName = data.name?.trim();
    const storeAgent = useAgentPlaygroundStore.getState().currentAgent;
    const activeAgent =
      storeAgent?.id === currentAgent.id ? storeAgent : currentAgent;

    // Nothing changed — no-op
    if (!newName || newName === activeAgent.name) {
      reset({ name: activeAgent.name });
      return;
    }

    const agentId = currentAgent.id;
    const renameState = renameStateRef.current;
    if (renameState.agentId !== agentId || renameState.inFlight === 0) {
      renameState.agentId = agentId;
      renameState.confirmedName = activeAgent.name;
      renameState.inFlight = 0;
      renameState.latestConfirmedRequestId = renameState.latestRequestId;
    }
    renameState.inFlight += 1;
    renameState.latestRequestId += 1;
    const requestId = renameState.latestRequestId;

    // Optimistic update: preserve latest store fields while reflecting the new name
    setCurrentAgent({ ...activeAgent, name: newName });
    reset({ name: newName });

    const queryKey = ["agent-playground", "graph", agentId];

    // Update the raw axios response cache so `select` (mapGraphToAgent) picks up the new name
    const updateCache = (name, expectedCurrentName) => {
      queryClient.setQueryData(queryKey, (old) => {
        if (!old?.data?.result) return old;
        if (
          expectedCurrentName !== undefined &&
          old.data.result.name !== expectedCurrentName
        ) {
          return old;
        }
        return {
          ...old,
          data: {
            ...old.data,
            result: { ...old.data.result, name },
          },
        };
      });
    };

    updateCache(newName);

    updateGraph(
      { id: agentId, name: newName },
      {
        onSuccess: () => {
          const state = renameStateRef.current;
          if (state.agentId !== agentId) return;
          state.inFlight = Math.max(0, state.inFlight - 1);
          if (requestId >= state.latestConfirmedRequestId) {
            state.latestConfirmedRequestId = requestId;
            state.confirmedName = newName;
          }
        },
        onError: () => {
          const state = renameStateRef.current;
          if (state.agentId !== agentId) return;
          state.inFlight = Math.max(0, state.inFlight - 1);
          if (requestId !== state.latestRequestId) return;

          const rollbackName = state.confirmedName;
          const latestAgent = useAgentPlaygroundStore.getState().currentAgent;
          if (latestAgent?.id === agentId) {
            setCurrentAgent({ ...latestAgent, name: rollbackName });
            reset({ name: rollbackName });
          }
          updateCache(rollbackName, newName);
        },
      },
    );
  };

  return (
    <EditableText
      control={control}
      fieldName="name"
      placeholder="Enter agent name"
      typographyProps={{
        typography: "m3",
        fontWeight: "fontWeightMedium",
        color: "text.primary",
        sx: {
          minWidth: "0",
          maxWidth: "150px",
          textOverflow: "ellipsis",
          overflow: "hidden",
          whiteSpace: "nowrap",
        },
      }}
      textFieldProps={{
        sx: {
          minWidth: "150px",
        },
        size: "small",
      }}
      onSubmit={handleSubmit(onSubmit)}
      reset={reset}
      readOnly={!canEditAgent}
    />
  );
}

AgentName.propTypes = {
  currentAgent: PropTypes.object.isRequired,
};
