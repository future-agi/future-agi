import React, { useEffect, useState } from "react";
import { Stack, TextField, Typography } from "@mui/material";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { enqueueSnackbar } from "src/components/snackbar";
import { useUpdateGraph } from "../../../api/agent-playground/agent-playground";
import {
  useAgentPlaygroundStore,
  useAgentPlaygroundStoreShallow,
  useWorkflowRunStoreShallow,
} from "../store";
import useCanEditAgent from "../hooks/useCanEditAgent";
import {
  DEFAULT_MAX_CONCURRENT_NODES,
  MAX_CONCURRENT_NODES_ERROR,
  MAX_CONCURRENT_NODES_LIMIT,
  MAX_CONCURRENT_NODES_SAVE_FAILED,
  MAX_CONCURRENT_NODES_TOO_LARGE_ERROR,
} from "../utils/constants";

// Returns { value } for a storable value, or { error } with the message to show.
function parseConcurrency(raw) {
  if (raw === "" || raw === null || raw === undefined) {
    return { error: MAX_CONCURRENT_NODES_ERROR };
  }
  const parsed = Number(raw);
  if (!Number.isInteger(parsed) || parsed < 1) {
    return { error: MAX_CONCURRENT_NODES_ERROR };
  }
  if (parsed > MAX_CONCURRENT_NODES_LIMIT) {
    return { error: MAX_CONCURRENT_NODES_TOO_LARGE_ERROR };
  }
  return { value: parsed };
}

// The server's own message when it answered (a refused value, missing
// permission), otherwise a generic save failure such as a network error.
// src/utils/axios.js rejects with the response body plus statusCode.
function saveErrorMessage(error) {
  const payload = error?.response?.data || error;
  const serverAnswered =
    Boolean(error?.response) || typeof payload?.statusCode === "number";
  if (serverAnswered) {
    for (const key of ["message", "result", "detail"]) {
      const text = payload?.[key];
      if (typeof text === "string" && text.trim()) return text;
    }
  }
  return MAX_CONCURRENT_NODES_SAVE_FAILED;
}

export default function StepConcurrencyControl() {
  const { canEditAgent } = useCanEditAgent();
  const { currentAgent, setCurrentAgent } = useAgentPlaygroundStoreShallow(
    (s) => ({
      currentAgent: s.currentAgent,
      setCurrentAgent: s.setCurrentAgent,
    }),
  );
  const { isRunning } = useWorkflowRunStoreShallow((s) => ({
    isRunning: s.isRunning,
  }));
  const { mutate: updateGraph } = useUpdateGraph();

  const storedValue =
    currentAgent?.max_concurrent_nodes ?? DEFAULT_MAX_CONCURRENT_NODES;
  const [value, setValue] = useState(String(storedValue));

  useEffect(() => {
    setValue(String(storedValue));
  }, [storedValue]);

  if (!currentAgent?.id) {
    return null;
  }

  const disabled = !canEditAgent || isRunning;

  const persist = (nextValue) => {
    const { value: parsed, error: invalidMessage } =
      parseConcurrency(nextValue);
    if (invalidMessage) {
      enqueueSnackbar(invalidMessage, { variant: "error" });
      setValue(String(storedValue));
      return;
    }
    if (parsed === storedValue) {
      setValue(String(parsed));
      return;
    }

    const previous = storedValue;
    setCurrentAgent({ ...currentAgent, max_concurrent_nodes: parsed });
    setValue(String(parsed));
    updateGraph(
      { id: currentAgent.id, max_concurrent_nodes: parsed },
      {
        onError: (error) => {
          const latestAgent = useAgentPlaygroundStore.getState().currentAgent;
          if (latestAgent?.id === currentAgent.id) {
            setCurrentAgent({ ...latestAgent, max_concurrent_nodes: previous });
            setValue(String(previous));
          }
          enqueueSnackbar(saveErrorMessage(error), { variant: "error" });
        },
      },
    );
  };

  return (
    <CustomTooltip
      type=""
      size="small"
      title="How many nodes of this agent may run at the same time. Nested agents apply this limit at each level, not once across the whole run."
      arrow
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{
          bgcolor: "background.paper",
          border: "1px solid",
          borderColor: "border.default",
          borderRadius: 1,
          px: 1.5,
          py: 0.5,
          height: 40.8,
        }}
      >
        <Typography
          typography="s2"
          fontWeight="fontWeightRegular"
          color="text.secondary"
          sx={{ whiteSpace: "nowrap" }}
        >
          Concurrent steps
        </Typography>
        <TextField
          type="number"
          size="small"
          disabled={disabled}
          value={value}
          onChange={(event) => setValue(event.target.value)}
          onBlur={() => persist(value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              event.target.blur();
            }
          }}
          inputProps={{
            min: 1,
            max: MAX_CONCURRENT_NODES_LIMIT,
            step: 1,
            "aria-label": "Concurrent steps",
          }}
          sx={{
            width: 64,
            "& .MuiInputBase-input": {
              py: 0.5,
              px: 0.75,
              textAlign: "center",
            },
          }}
        />
      </Stack>
    </CustomTooltip>
  );
}
