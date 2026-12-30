import PropTypes from "prop-types";
import { Box, Button, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";

import Section from "src/components/section";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { paths } from "src/routes/paths";
import {
  OMEGA_PRODUCT,
  PRODUCT_STATUS,
} from "src/sections/omega/shell/rollout";
import { useOmegaConsole } from "src/sections/omega/shell/useOmegaConsole";
import { useOmegaProductStatus } from "src/sections/omega/shell/useOmegaProducts";

function Entry() {
  const status = useOmegaProductStatus(OMEGA_PRODUCT.DEPLOYMENTS);
  if (status !== PRODUCT_STATUS.ADMITTED) return null;
  return (
    <Section
      variant="panel"
      sx={{ mt: 4, px: 2.5, py: 2 }}
      data-testid="slack-for-deployments-entry"
    >
      <Box display="flex" alignItems="center" gap={2} flexWrap="wrap">
        <Box flex="1 1 260px" minWidth={0}>
          <Typography
            component="h2"
            sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}
          >
            Slack for deployment messages
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            A connection of its own, for messages when a deployment goes live,
            fails or is rolled back.
          </Typography>
        </Box>
        <Button
          component={RouterLink}
          to={paths.dashboard.settings.deploymentSlack}
          variant="outlined"
          size="small"
          aria-label="Open Slack for deployment messages"
        >
          Open
        </Button>
      </Box>
    </Section>
  );
}

/**
 * The way to the Slack workspace that deployments write to. It is the one of
 * the selected workspace, so the page of another workspace does not offer it.
 */
export default function SlackForDeploymentsEntry({ workspaceRouteId }) {
  const { enabled } = useOmegaConsole();
  const { currentWorkspaceId } = useWorkspace() ?? {};
  if (!enabled) return null;
  if (workspaceRouteId && workspaceRouteId !== currentWorkspaceId) return null;
  return <Entry />;
}

SlackForDeploymentsEntry.propTypes = { workspaceRouteId: PropTypes.string };
