// Adapted from the step concurrency control in community PR #2455.
import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { TextField } from "@mui/material";
import { useUpdateGraph } from "../../../api/agent-playground/agent-playground";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import {
  useAgentPlaygroundStore,
  useAgentPlaygroundStoreShallow,
} from "../store";
import useCanEditAgent from "../hooks/useCanEditAgent";
import { DEFAULT_MAX_CONCURRENT_NODES } from "../utils/constants";

const HELP_TEXT =
  "How many steps may run at the same time. Lower it if your provider keys hit rate limits.";
const NOT_A_NUMBER = "Enter a whole number.";
const SAVE_FAILED = "Couldn't save the setting.";

const setStoredValue = (agentId, value) => {
  const agent = useAgentPlaygroundStore.getState().currentAgent;
  if (agent?.id !== agentId) return;
  useAgentPlaygroundStore
    .getState()
    .setCurrentAgent({ ...agent, max_concurrent_nodes: value });
};

export default function StepConcurrencyControl({ onBusyChange }) {
  const { canEditAgent } = useCanEditAgent();
  const { agentId, storedValue } = useAgentPlaygroundStoreShallow((s) => ({
    agentId: s.currentAgent?.id,
    storedValue:
      s.currentAgent?.max_concurrent_nodes ?? DEFAULT_MAX_CONCURRENT_NODES,
  }));
  const { mutate: updateGraph, isPending } = useUpdateGraph({
    meta: { errorHandled: true },
  });

  const [value, setValue] = useState(String(storedValue));
  const [error, setError] = useState("");

  useEffect(() => {
    setValue(String(storedValue));
  }, [storedValue]);

  const persist = () => {
    if (!agentId || isPending) return;
    const parsed = Number(value);
    if (value.trim() === "" || !Number.isInteger(parsed)) {
      setError(NOT_A_NUMBER);
      return;
    }
    setError("");
    if (parsed === storedValue) return;

    const previous = storedValue;
    setStoredValue(agentId, parsed);
    onBusyChange?.(true);
    updateGraph(
      { id: agentId, max_concurrent_nodes: parsed },
      {
        onError: (err) => {
          setStoredValue(agentId, previous);
          setValue(String(previous));
          setError(getInlineActionErrorMessage(err, SAVE_FAILED));
        },
        onSettled: () => onBusyChange?.(false),
      },
    );
  };

  return (
    <TextField
      type="number"
      size="small"
      fullWidth
      label="Max parallel steps"
      value={value}
      disabled={!canEditAgent || isPending}
      error={Boolean(error)}
      helperText={error || HELP_TEXT}
      onChange={(event) => {
        setValue(event.target.value);
        setError("");
      }}
      onBlur={persist}
      onKeyDown={(event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          persist();
        }
      }}
      inputProps={{ min: 1, max: 50, step: 1 }}
    />
  );
}

StepConcurrencyControl.propTypes = {
  onBusyChange: PropTypes.func,
};
