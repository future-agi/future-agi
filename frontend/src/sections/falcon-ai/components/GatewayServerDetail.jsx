import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";

// A server of the organization's AI Gateway in Chat's connector list
// (fetchConnectors, source "gateway"). The connector API has no record of it.
// eslint-disable-next-line react-refresh/only-export-components
export const isGatewayServer = (connector) => connector?.source === "gateway";

const gatewayServerHref = (connector) =>
  connector?.app_id
    ? `${paths.dashboard.gateway.connectors}?app=${encodeURIComponent(connector.app_id)}`
    : `${paths.dashboard.gateway.mcp}?tab=servers`;

// What Chat's connector pane shows for one: where it is managed, instead of
// Edit, Re-authenticate and Disconnect, which act on Chat's own connectors.
export default function GatewayServerDetail({ connector }) {
  return (
    <Box
      data-testid="gateway-server-detail"
      sx={{ flex: 1, overflow: "auto", p: 3 }}
    >
      <Typography sx={{ fontSize: 14, fontWeight: 600 }}>
        {connector.name}
      </Typography>
      <Typography sx={{ fontSize: 11, color: "text.secondary", mt: 0.5 }}>
        This server belongs to your organization&apos;s AI Gateway. Chat uses
        its tools through the gateway. Its address, key and tools are managed
        there.
      </Typography>
      {connector.server_url && (
        <Box
          sx={{
            mt: 2,
            p: 1.5,
            borderRadius: "8px",
            bgcolor: "background.neutral",
          }}
        >
          <Typography sx={{ fontSize: 11, color: "text.disabled", mb: 0.25 }}>
            Server URL
          </Typography>
          <Typography
            sx={{
              fontSize: 11,
              fontFamily: "monospace",
              color: "text.secondary",
              overflowWrap: "anywhere",
            }}
          >
            {connector.server_url}
          </Typography>
        </Box>
      )}
      <Button
        component={RouterLink}
        to={gatewayServerHref(connector)}
        size="small"
        variant="outlined"
        startIcon={<Iconify icon="solar:square-top-down-linear" width={13} />}
        sx={{ mt: 2 }}
      >
        Open in AI Gateway
      </Button>
    </Box>
  );
}

GatewayServerDetail.propTypes = {
  connector: PropTypes.shape({
    name: PropTypes.string,
    app_id: PropTypes.string,
    server_url: PropTypes.string,
  }).isRequired,
};
