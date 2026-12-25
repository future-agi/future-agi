import React, { useId } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import Typography from "@mui/material/Typography";

/**
 * The choice to keep answering during a switch, with what it costs and what it
 * does not cover. Each copy keeps its own data, and nothing carries it over.
 * The second copy is an ordinary copy from then on, and when it stops is up to
 * the server's scaling: the text promises no time.
 *
 * A conversation belongs to the copy that made it: calls for it are refused
 * while that copy is replaced. Everything outside Studio's API, and its store,
 * belongs to the first copy: those calls wait for it, up to 30 seconds.
 */
export default function KeepTrafficChoice({ checked, disabled, onChange }) {
  const helpId = useId();
  return (
    <Box data-testid="keep-traffic">
      <FormControlLabel
        disabled={disabled}
        control={
          <Checkbox
            size="small"
            checked={checked}
            onChange={(event) => onChange(event.target.checked)}
            inputProps={{ "aria-describedby": helpId }}
          />
        }
        label={
          <Typography typography="s1">
            Keep answering new conversations and runs
          </Typography>
        }
        sx={{ mr: 0 }}
      />
      <Box
        id={helpId}
        sx={{ pl: 3.5, display: "flex", flexDirection: "column", gap: 0.75 }}
      >
        <Typography typography="s2" color="text.primary">
          A second copy of the agent answers them during the switch. It has its
          own data: it does not know what the agent saved on its disk, and what
          it saves is not seen by the first copy. Leave this off if the agent
          keeps files or notes of its own.
        </Typography>
        <Typography typography="s2" color="text.secondary">
          The second copy starts first, so the switch takes longer. It counts as
          usage while it runs, and it can stay on for some time after the
          switch. Messages in conversations that are already open can fail for a
          short time. Calls of LangGraph clients, A2A, MCP and your own routes,
          and calls to the agent&apos;s store, wait while the first copy is
          replaced, and fail after 30 seconds.
        </Typography>
      </Box>
    </Box>
  );
}

KeepTrafficChoice.propTypes = {
  checked: PropTypes.bool.isRequired,
  disabled: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};
