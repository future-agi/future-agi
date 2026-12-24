import React from "react";
import PropTypes from "prop-types";
import { Alert, Link, Typography } from "@mui/material";
import {
  CACHE_CONFIG_KEY,
  CACHE_CONFIG_PATH_ENV,
  CACHE_SETUP_DOCS_URL,
} from "../utils/cacheSetup";
import Box from "@mui/material/Box";
import { GATEWAY_MONO } from "../utils/fonts";

/**
 * Tells the operator how to turn on the gateway's own response cache, which
 * the console cannot do. Org-level caching only takes effect once it is on.
 *
 * gatewayCacheEnabled: true hides the notice, false says the gateway cache is
 * off, undefined (gateway config not known) states the requirement.
 */
const GatewayCacheSetupNotice = ({ gatewayCacheEnabled, sx }) => {
  if (gatewayCacheEnabled === true) return null;

  const lead =
    gatewayCacheEnabled === false
      ? "Response caching is off on this gateway, and the console cannot turn it on."
      : "Organization caching works only when the gateway's response cache is on. Self-hosted gateways ship with it off.";

  return (
    <Alert severity="info" sx={sx} data-testid="gateway-cache-setup-notice">
      <Typography variant="body2">
        {lead} Set{" "}
        <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
          {CACHE_CONFIG_KEY}
        </Box>{" "}
        in the gateway config file that{" "}
        <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
          {CACHE_CONFIG_PATH_ENV}
        </Box>{" "}
        points to, then restart the gateway.{" "}
        <Link
          color="text.link"
          href={CACHE_SETUP_DOCS_URL}
          target="_blank"
          rel="noopener noreferrer"
          underline="hover"
        >
          How to enable the gateway response cache
        </Link>
      </Typography>
    </Alert>
  );
};

GatewayCacheSetupNotice.propTypes = {
  gatewayCacheEnabled: PropTypes.bool,
  sx: PropTypes.object,
};

export default GatewayCacheSetupNotice;
