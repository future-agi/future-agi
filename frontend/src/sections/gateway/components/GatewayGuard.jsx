import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { useLocation } from "react-router-dom";
import ContentSkeleton from "src/components/content-skeleton";
import { gatewayPageTitle } from "../utils/gatewayPageTitle";
import { useGatewayContext } from "../context/useGatewayContext";
import GatewayEmptyState from "./GatewayEmptyState";
import GatewayPageFrame from "./frame/GatewayPageFrame";

const GatewayGuard = ({ children }) => {
  const { gatewayId, isLoading, isRefreshing, refreshGateways, error } =
    useGatewayContext();
  const { pathname } = useLocation();
  const [isRetrying, setIsRetrying] = useState(false);
  const retryInFlight = useRef(false);
  const retryPending = Boolean(isRefreshing || isRetrying);

  const handleRetry = async () => {
    if (retryInFlight.current || isRefreshing) return;
    retryInFlight.current = true;
    setIsRetrying(true);
    try {
      await refreshGateways();
    } catch {
      // The context owns the read error; never expose a raw rejection here.
    } finally {
      retryInFlight.current = false;
      setIsRetrying(false);
    }
  };

  // A failed background read must not replace a usable cached page.
  if (gatewayId) return children;

  const pageTitle = gatewayPageTitle(pathname) || "AI Gateway";

  // First load: the page's own frame and title with skeleton rows, so the
  // page doesn't flash a full-screen spinner before it renders.
  if (isLoading && !isRetrying) {
    return (
      <GatewayPageFrame title={pageTitle}>
        <ContentSkeleton data-testid="gateway-guard-loading" />
      </GatewayPageFrame>
    );
  }

  return (
    <GatewayPageFrame title={pageTitle} testId="gateway-guard-empty">
      <Box aria-busy={retryPending}>
        <GatewayEmptyState
          variant="no-gateway"
          title={
            retryPending
              ? "Checking gateway availability"
              : error
                ? undefined
                : "No gateway available"
          }
          description={
            retryPending
              ? "Waiting for the gateway list. Your page will open when a gateway is available."
              : error
                ? undefined
                : "No gateway is available for this organization. Contact your administrator, or try again to check."
          }
          onAction={handleRetry}
          actionLabel={retryPending ? "Trying again..." : "Try again"}
          actionDisabled={retryPending}
          errorMessage={error ? "The gateway request failed." : undefined}
        />
      </Box>
      {retryPending && (
        <Typography
          role="status"
          typography="s2"
          color="text.secondary"
          sx={{ textAlign: "center" }}
        >
          Checking for an available gateway...
        </Typography>
      )}
    </GatewayPageFrame>
  );
};

GatewayGuard.propTypes = {
  children: PropTypes.node.isRequired,
};

export default GatewayGuard;
