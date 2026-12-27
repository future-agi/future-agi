import React from "react";

import RequestLoggingOffBanner from "../components/RequestLoggingOffBanner";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";

// Runs are read from the stored request logs, so with log storage off an
// empty list does not mean that no agent ran.
export default function RunsLoggingNotice() {
  const { gatewayId } = useGatewayContext();
  const { data: config } = useGatewayConfig(gatewayId, {
    meta: { errorHandled: true },
  });
  return (
    <RequestLoggingOffBanner
      logging={config?.logging}
      storageMode={config?.gateway_log_storage_mode}
    />
  );
}
