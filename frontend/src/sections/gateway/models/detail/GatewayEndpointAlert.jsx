import React from "react";
import PropTypes from "prop-types";
import { Alert, Button, Typography } from "@mui/material";

import { REPORTED_ENDPOINT_NOTE } from "../../utils/gatewayEndpoint";
import {
  BASE_URL_UNAVAILABLE,
  PLACEHOLDER_BASE_URL,
  PLACEHOLDER_REQUEST_NOTE,
  trimBaseUrl,
} from "../../utils/snippetBaseUrl";
import { isPlaceholderEndpoint } from "./endpointResolver";
import { Mono } from "./Section";

export default function GatewayEndpointAlert({
  endpoint,
  reportedBaseUrl,
  deploymentModeConfirmed = false,
  retryDeploymentMode,
  includeReported = true,
  testId,
}) {
  if (!isPlaceholderEndpoint(endpoint)) {
    if (endpoint?.asReported) {
      return (
        <Typography typography="s3" color="text.secondary" data-testid={testId}>
          {REPORTED_ENDPOINT_NOTE}
        </Typography>
      );
    }
    return null;
  }

  const reported = includeReported ? trimBaseUrl(reportedBaseUrl) : "";
  const showReported = Boolean(reported && reported !== PLACEHOLDER_BASE_URL);
  const baseNote =
    endpoint?.kind === "placeholder"
      ? PLACEHOLDER_REQUEST_NOTE
      : BASE_URL_UNAVAILABLE;

  return (
    <Alert
      severity="info"
      data-testid={testId}
      action={
        !deploymentModeConfirmed && retryDeploymentMode ? (
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={() => retryDeploymentMode()}
          >
            Try deployment mode again
          </Button>
        ) : undefined
      }
    >
      <Typography typography="s2">{baseNote}</Typography>
      <Typography typography="s2" sx={{ mt: 0.5 }}>
        Set <Mono>AGENTCC_GATEWAY_PUBLIC_URL</Mono> on the gateway so snippets
        use your public endpoint.
        {showReported && (
          <>
            {" "}
            Reported endpoint: <Mono>{reported}</Mono>.
          </>
        )}
      </Typography>
    </Alert>
  );
}

GatewayEndpointAlert.propTypes = {
  endpoint: PropTypes.object,
  reportedBaseUrl: PropTypes.string,
  deploymentModeConfirmed: PropTypes.bool,
  retryDeploymentMode: PropTypes.func,
  includeReported: PropTypes.bool,
  testId: PropTypes.string,
};
