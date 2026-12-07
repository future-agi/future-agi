import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Box, TextField, Tooltip } from "@mui/material";
import {
  attemptsPatch,
  attemptsPerTaskOf,
  costEstimateOf,
} from "../../_mock/rlRuns";

/*
  The cost of one training run, worked out in the open: train tasks ×
  attempts per task × credits per attempt. Attempts per task is the user's
  own number (it is set in their trainer); the estimate follows it.
*/
export default function RlCostLine({ envState, patch, disabled, tasks }) {
  /* `tasks`: how many train tasks the chosen way in can run, when fewer. */
  const base = costEstimateOf(envState);
  const n = tasks ?? base.tasks;
  const cost = { ...base, tasks: n, credits: n * base.perTask * base.each };
  const [draft, setDraft] = useState(String(attemptsPerTaskOf(envState)));
  useEffect(() => {
    setDraft(String(attemptsPerTaskOf(envState)));
  }, [envState]);
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "center", flexWrap: "wrap" }}
    >
      <Tooltip
        arrow
        title="Train tasks only: the test split is never trained on. Cancelled attempts are free."
      >
        <Box
          component="span"
          sx={{
            borderBottom: "1px dotted",
            borderColor: "text.disabled",
            cursor: "help",
          }}
        >
          {`≈ ${cost.credits.toLocaleString()} credits per run`}
        </Box>
      </Tooltip>
      <Box component="span" sx={{ color: "text.tertiary", ml: 0.75 }}>
        {`· ${cost.tasks} train tasks ×`}
      </Box>
      <TextField
        size="small"
        type="number"
        value={draft}
        disabled={disabled || !patch}
        onChange={(e) => {
          setDraft(e.target.value);
          const p = attemptsPatch(e.target.value);
          if (p) patch?.(p);
        }}
        inputProps={{ min: 1, max: 500, "aria-label": "Attempts per task" }}
        sx={{
          width: 64,
          mx: 0.75,
          "& .MuiInputBase-root": { height: 24, typography: "s2" },
          "& .MuiInputBase-input": { py: 0, px: 1 },
        }}
      />
      <Box component="span" sx={{ color: "text.tertiary" }}>
        {`attempts × ${cost.each} credits each`}
      </Box>
    </Box>
  );
}
RlCostLine.propTypes = {
  envState: PropTypes.object.isRequired,
  /* Null for a read-only view: the attempts can't be changed. */
  patch: PropTypes.func,
  disabled: PropTypes.bool,
  tasks: PropTypes.number,
};
