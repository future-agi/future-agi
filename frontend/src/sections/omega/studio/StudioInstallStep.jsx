import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";

import CopyableCommand from "./CopyableCommand";
import StudioIcon from "./StudioIcon";
import { INSTALL } from "./studio-copy";

// Step 1 of "Start omega dev": how to get the Omega CLI.
// - When VITE_OMEGA_CLI_PACKAGE names a valid published npm package, renders
//   `npm install -g <pkg>` (and optional `npx <pkg> dev` hint).
// - When unset/empty, renders a "Get the Omega CLI" fallback block with a
//   working link to the CLI installation docs (non-npm install paths).
// - When set to an invalid override, both props are null and the step hides.
export default function StudioInstallStep({
  command,
  npxCommand,
  fallbackDocsUrl,
}) {
  if (command) {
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

  if (fallbackDocsUrl) {
    return (
      <Box data-testid="studio-install" data-state="docs">
        <Typography
          variant="s1"
          fontWeight="fontWeightMedium"
          color="text.primary"
          component="p"
          sx={{ mb: 0.5 }}
        >
          {INSTALL.fallbackHeading}
        </Typography>
        <Typography
          variant="s2"
          color="text.secondary"
          component="p"
          sx={{ mb: 0.75 }}
        >
          {INSTALL.fallbackBody}
        </Typography>
        <Link
          href={fallbackDocsUrl}
          target="_blank"
          rel="noopener noreferrer"
          underline="hover"
          data-testid="studio-install-docs-link"
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            typography: "s2",
          }}
        >
          {INSTALL.fallbackDocsLink}
          <StudioIcon name="external" size={13} />
        </Link>
      </Box>
    );
  }

  return null;
}

StudioInstallStep.propTypes = {
  command: PropTypes.string,
  npxCommand: PropTypes.string,
  fallbackDocsUrl: PropTypes.string,
};
