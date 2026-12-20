import React from "react";
import PropTypes from "prop-types";
import Typography from "@mui/material/Typography";

import { MCP_RUNTIME_NOTICE } from "./runtimeStrings";
import {
  HOSTED_UNAVAILABLE_MESSAGE,
  isHostedDeployment,
  useOptionalGatewayContext,
} from "./hooks/hostedAvailability";

export default function RuntimeNotice({ hosted: hostedProp, status } = {}) {
  const gwCtx = useOptionalGatewayContext();
  const hosted = isHostedDeployment({
    status,
    gatewayHosted: hostedProp ?? gwCtx?.hosted,
    deploymentModeConfirmed: gwCtx?.deploymentModeConfirmed,
  });
  return (
    <Typography typography="s2" color="text.secondary" role="status">
      {hosted ? HOSTED_UNAVAILABLE_MESSAGE : MCP_RUNTIME_NOTICE}
    </Typography>
  );
}

RuntimeNotice.propTypes = {
  hosted: PropTypes.bool,
  status: PropTypes.object,
};
