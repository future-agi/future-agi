import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import { useTheme } from "@mui/material/styles";

import { pill } from "src/sections/omega/deployments/components/StatusChip";
import { statusColors } from "src/utils/runStatus";

import { environmentsOf, sourceLabel, statusLabel } from "../lib/format";

const ROLE = {
  live: "success",
  deploying: "info",
  failed: "danger",
  stopped: "neutral",
  none: "neutral",
};

/** "Hosted" or "Local": where the agent's record lives. */
export function SourceChip({ source }) {
  return (
    <Box
      component="span"
      sx={{ ...pill, bgcolor: "background.subtle", color: "text.secondary" }}
      data-testid="agent-source"
    >
      {sourceLabel(source)}
    </Box>
  );
}

SourceChip.propTypes = { source: PropTypes.oneOf(["hosted", "local"]) };

/** One environment and its status ("prod · Live"); "none" is muted. */
export function EnvironmentChip({ environment }) {
  const theme = useTheme();
  const muted = environment.status === "none";
  const colors = statusColors(theme, ROLE[environment.status] || "neutral");
  return (
    <Box
      component="span"
      data-testid={`env-chip-${environment.name}`}
      data-status={environment.status}
      aria-label={`${environment.name}: ${statusLabel(environment.status)}`}
      sx={{
        ...pill,
        ...(muted
          ? {
              color: "text.disabled",
              bgcolor: "transparent",
              borderColor: "divider",
            }
          : {
              color: colors.fg,
              bgcolor: colors.bg,
              borderColor: colors.border,
            }),
      }}
    >
      <Box
        component="span"
        aria-hidden
        sx={{
          width: 6,
          height: 6,
          borderRadius: "50%",
          bgcolor: muted ? "text.disabled" : colors.solid,
        }}
      />
      {environment.name} · {statusLabel(environment.status)}
    </Box>
  );
}

EnvironmentChip.propTypes = {
  environment: PropTypes.shape({
    name: PropTypes.string.isRequired,
    status: PropTypes.string.isRequired,
  }).isRequired,
};

/** The four environments in protocol order (local, dev, staging, prod). */
export function EnvironmentChips({ agent }) {
  return (
    <Box
      data-testid="agent-environments"
      sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}
    >
      {environmentsOf(agent).map((environment) => (
        <EnvironmentChip key={environment.name} environment={environment} />
      ))}
    </Box>
  );
}

EnvironmentChips.propTypes = { agent: PropTypes.object.isRequired };
