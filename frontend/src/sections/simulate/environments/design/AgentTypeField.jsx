import PropTypes from "prop-types";
import { useState } from "react";
import { MenuItem, Stack, TextField, Typography } from "@mui/material";

/* The kind of agent the environment tests, on the design's brief. The builder
   proposes it with a reason or asks; picking here answers in the chat. Keyed
   by the builder's question, so a new question starts it fresh. */
export default function AgentTypeField({
  value,
  reason,
  options,
  fixed,
  disabled,
  onPick,
}) {
  // The pick stays shown, and can't be sent twice, until the builder replies.
  const [sent, setSent] = useState(null);
  const picked = options.find((o) => o.id === value || o.label === value);
  if (fixed || !options.length)
    return (
      <Stack spacing={0.25}>
        <span>{picked?.label || value}</span>
        {reason && <Reason text={reason} />}
      </Stack>
    );
  return (
    <Stack spacing={0.5} alignItems="flex-start">
      <TextField
        select
        size="small"
        value={sent ?? picked?.id ?? ""}
        disabled={disabled || sent !== null}
        onChange={(event) => {
          const option = options.find((o) => o.id === event.target.value);
          setSent(option.id);
          onPick(option);
        }}
        SelectProps={{
          displayEmpty: true,
          renderValue: (id) =>
            options.find((o) => o.id === id)?.label || value || "Pick one",
        }}
        inputProps={{ "aria-label": "Agent type" }}
        sx={{ minWidth: 200 }}
      >
        {options.map((o) => (
          <MenuItem key={o.id} value={o.id} disabled={!o.available}>
            <Stack>
              <Typography sx={{ typography: "s1" }}>{o.label}</Typography>
              {!o.available && o.note && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {o.note}
                </Typography>
              )}
            </Stack>
          </MenuItem>
        ))}
      </TextField>
      {reason && <Reason text={reason} />}
    </Stack>
  );
}

const Reason = ({ text }) => (
  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
    {text}
  </Typography>
);
Reason.propTypes = { text: PropTypes.string };

AgentTypeField.propTypes = {
  value: PropTypes.string,
  reason: PropTypes.string,
  options: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      label: PropTypes.string,
      available: PropTypes.bool,
      note: PropTypes.string,
    }),
  ).isRequired,
  // Taken from the agent the build started from; it can't change.
  fixed: PropTypes.bool,
  disabled: PropTypes.bool,
  onPick: PropTypes.func.isRequired,
};
