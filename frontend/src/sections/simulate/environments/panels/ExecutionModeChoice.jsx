import PropTypes from "prop-types";
import { useId } from "react";
import { Box, Radio, Typography } from "@mui/material";
import { PROVIDER_EXECUTION_MODE } from "src/api/simulate-environments/preflightPayload";
import Label from "../components/Label";

const EXECUTION_MODE_TITLE = "How to test the agent";

const EXECUTION_MODE_META = {
  [PROVIDER_EXECUTION_MODE.CONNECT_ONLY]: {
    label: "Connect only",
    description:
      "Calls your live agent as-is. Tools reach your own external systems (no seeded sandbox DB).",
  },
  [PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT]: {
    label: "Clone & rewire",
    description:
      "Clones the agent per scenario and rewires its tool webhooks to your repository's sandbox server and seeded DB.",
  },
  [PROVIDER_EXECUTION_MODE.ENVIRONMENT_BACKED]: {
    label: "Environment backed",
    description:
      "Your repository provisions an ephemeral agent wired to its sandbox backend and seeded DB.",
  },
};

// Two modes fit side by side as tiles; three or more get a full-width row each.
export default function ExecutionModeChoice({ modes, value, onChange }) {
  const name = useId();
  return (
    <Box>
      <Label>{EXECUTION_MODE_TITLE}</Label>
      <Box
        role="radiogroup"
        aria-label={EXECUTION_MODE_TITLE}
        sx={{
          display: "grid",
          gap: 0.75,
          mt: 0.75,
          gridTemplateColumns:
            modes.length > 2 ? "1fr" : "repeat(2, minmax(0, 1fr))",
        }}
      >
        {modes.map((mode) => {
          const on = mode === value;
          return (
            <Box
              key={mode}
              component="label"
              sx={{
                display: "flex",
                alignItems: "flex-start",
                gap: 1,
                px: 1.25,
                py: 1,
                borderRadius: 1,
                cursor: "pointer",
                border: "1px solid",
                borderColor: on ? "text.primary" : "divider",
                bgcolor: on ? "action.selected" : "background.paper",
              }}
            >
              <Radio
                size="small"
                name={name}
                value={mode}
                checked={on}
                onChange={() => onChange(mode)}
                inputProps={{
                  "aria-label": EXECUTION_MODE_META[mode].label,
                  "aria-describedby": `${name}-${mode}`,
                }}
                sx={{ p: 0, mt: "2px" }}
              />
              <Box sx={{ minWidth: 0 }}>
                <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                  {EXECUTION_MODE_META[mode].label}
                </Typography>
                <Typography
                  id={`${name}-${mode}`}
                  sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
                >
                  {EXECUTION_MODE_META[mode].description}
                </Typography>
              </Box>
            </Box>
          );
        })}
      </Box>
    </Box>
  );
}

ExecutionModeChoice.propTypes = {
  modes: PropTypes.arrayOf(PropTypes.string).isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
};
