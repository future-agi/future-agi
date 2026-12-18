// Adapted from the step concurrency control in community PR #2455.
import React, { useEffect, useRef, useState } from "react";
import { TextField } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useUpdateGraph } from "../../../api/agent-playground/agent-playground";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import { useAgentPlaygroundStoreShallow } from "../store";
import useCanEditAgent from "../hooks/useCanEditAgent";

const HELP_TEXT =
  "How many steps may run at the same time. Lower it if your provider keys hit rate limits.";
const NOT_A_NUMBER = "Enter a whole number.";
const SAVE_FAILED = "Couldn't save the setting.";

export default function StepConcurrencyControl() {
  const { canEditAgent } = useCanEditAgent();
  const { agentId, storedValue } = useAgentPlaygroundStoreShallow((s) => ({
    agentId: s.currentAgent?.id,
    storedValue: s.currentAgent?.max_concurrent_nodes,
  }));

  const mountedRef = useRef(true);
  const [error, setError] = useState("");
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Mutation-level, so a failure after the popover closed still reports.
  const { mutate: updateGraph, isPending } = useUpdateGraph({
    meta: { errorHandled: true },
    onError: (err) => {
      const message = getInlineActionErrorMessage(err, SAVE_FAILED);
      if (mountedRef.current) setError(message);
      else enqueueSnackbar(message, { variant: "error" });
    },
  });

  const [value, setValue] = useState(String(storedValue ?? ""));
  // Escape cancels: the blur that follows must not save the typed value.
  const cancelledRef = useRef(false);

  useEffect(() => {
    setValue(String(storedValue ?? ""));
  }, [storedValue]);

  if (storedValue === undefined || storedValue === null) return null;

  const persist = () => {
    if (cancelledRef.current || isPending) return;
    const parsed = Number(value);
    if (value.trim() === "" || !Number.isInteger(parsed)) {
      setError(NOT_A_NUMBER);
      return;
    }
    setError("");
    if (parsed === storedValue) return;
    updateGraph({ id: agentId, max_concurrent_nodes: parsed });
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
      onFocus={() => {
        cancelledRef.current = false;
      }}
      onChange={(event) => {
        setValue(event.target.value);
        setError("");
      }}
      onBlur={persist}
      onKeyDown={(event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          persist();
        } else if (event.key === "Escape") {
          cancelledRef.current = true;
          setValue(String(storedValue));
          setError("");
        }
      }}
      inputProps={{ step: 1 }}
    />
  );
}
