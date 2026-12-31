import React from "react";
import PropTypes from "prop-types";
import Skeleton from "@mui/material/Skeleton";

import { GatewayEmptyState } from "../../components/frame";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { useMCPStatus } from "../hooks/useMCPConfig";
import MCPGuardrailsTab from "../MCPGuardrailsTab";

const GuardrailsTab = ({ gatewayId }) => {
  const {
    data: config,
    isLoading,
    isError,
    refetch,
  } = useGatewayConfig(gatewayId);
  const { data: mcpStatus } = useMCPStatus(gatewayId);

  if (isLoading) return <Skeleton variant="rounded" height={240} />;
  if (isError) {
    return (
      <GatewayEmptyState
        variant="error"
        icon="monitoring"
        title="Organization MCP guardrails could not be loaded"
        description="The organization's gateway config did not load. Try again."
        actionLabel="Try again"
        onAction={() => refetch?.()}
      />
    );
  }

  return (
    <MCPGuardrailsTab
      config={config}
      mcpStatus={mcpStatus}
      gatewayId={gatewayId}
      onReload={refetch}
    />
  );
};

GuardrailsTab.propTypes = {
  gatewayId: PropTypes.string.isRequired,
};

export default GuardrailsTab;
