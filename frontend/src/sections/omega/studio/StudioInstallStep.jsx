import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import CopyableCommand from "./CopyableCommand";
import { INSTALL } from "./studio-copy";

// Step 1 of "Start omega dev": how to get the Omega CLI. Defaults to
// `@future-agi/omega` when VITE_OMEGA_CLI_PACKAGE is unset (release-config.js);
// invalid overrides resolve to null and hide the step safely.
export default function StudioInstallStep({ command, npxCommand }) {
  if (!command) return null;
  return (
    <Box data-testid="studio-install" data-state="command">
      <Typography
        variant="s1"
        color="text.secondary"
        component="p"
        sx={{ mb: 1 }}
      >
        {INSTALL.step}
      </Typography>
      <CopyableCommand command={command} testId="studio-install-command" />
      <Typography
        variant="s2"
        color="text.disabled"
        component="p"
        sx={{ mt: 0.5 }}
      >
        {INSTALL.requirement}
        {npxCommand ? ` Or run directly with ${npxCommand}.` : ""}
      </Typography>
    </Box>
  );
}

StudioInstallStep.propTypes = {
  command: PropTypes.string,
  npxCommand: PropTypes.string,
};
