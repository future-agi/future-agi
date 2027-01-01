/* eslint-disable react-refresh/only-export-components */
import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Divider from "@mui/material/Divider";
import Tab from "@mui/material/Tab";
import Typography from "@mui/material/Typography";

import { SegmentedTabs } from "src/components/tabs/tabs";

import { GatewayStatusChip } from "../components/frame";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";
import { GatewayIcon } from "../shell/gateway-icons";
import MCPStatusBanner, { mcpVerdict } from "../mcp/MCPStatusBanner";
import RuntimeNotice from "../mcp/runtimeNotice";
import {
  isHostedClosed,
  isHostedDeployment,
  useOptionalGatewayContext,
} from "../mcp/hooks/hostedAvailability";
import TurnOffMCPDialog from "../mcp/TurnOffMCPDialog";
import { MCPClientsBlockedNotice } from "../mcp/clients/MCPClientsAccessNotice";
import { isClientOAuthStatusKnown } from "../mcp/clients/clientStatus";
import { useMCPStatus } from "../mcp/hooks/useMCPConfig";
import {
  releaseFeatures,
  releaseSwitchesOff,
} from "../mcp/hooks/useMCPReleaseFeatures";
import { useMCPToggleActions } from "../mcp/hooks/useMCPToggleActions";
import { toolCallFeatures } from "../mcp/hooks/useMCPToolCallFeatures";
import { shownMCPTabs } from "../mcp/tabs";
import OverviewTab from "../mcp/overview/OverviewTab";
import ConnectTab from "../mcp/connect/ConnectTab";
import ServersTab from "../mcp/servers/ServersTab";
import VirtualServersTab from "../mcp/virtual/VirtualServersTab";
import RegistryTab from "../mcp/registry/RegistryTab";
import ResourcesTab from "../mcp/resources/ResourcesTab";
import PromptsTab from "../mcp/prompts/PromptsTab";
import PlaygroundTab from "../mcp/playground/PlaygroundTab";
import GuardrailsTab from "../mcp/guardrails/GuardrailsTab";
import ApprovalsTab from "../mcp/approvals/ApprovalsTab";
import CredentialsTab from "../mcp/credentials/CredentialsTab";
import MCPClientsTab from "../mcp/clients/MCPClientsTab";
import TrustTab from "../mcp/trust/TrustTab";
import ToolCallsTab from "../mcp/calls/ToolCallsTab";
import SiemExportDrawer from "../mcp/calls/SiemExportDrawer";
import McpAnalyticsDashboard from "../mcp/calls/McpAnalyticsDashboard";

export const CALLS_SUB_TABS = [
  { id: "analytics", label: "Analytics" },
  { id: "log", label: "Call log" },
];

export const MCP_SUB_TABS = [
  { id: "overview", label: "Overview and connect" },
  { id: "servers", label: "Servers" },
  { id: "virtual", label: "Virtual servers" },
  { id: "registry", label: "Registry" },
  { id: "resources", label: "Resources and prompts" },
];

export const SECURITY_SUB_TABS = [
  { id: "guardrails", label: "Guardrails" },
  { id: "approvals", label: "Approvals" },
  { id: "credentials", label: "Credentials" },
  { id: "clients", label: "MCP clients" },
  { id: "trust", label: "Tool trust" },
];

/** Maps legacy /dashboard/gateway/mcp/:slug or ?tab=<slug> to { hub, sub }. */
export function mapLegacyMcpSlugToHub(slug) {
  const key = String(slug || "")
    .trim()
    .toLowerCase();
  switch (key) {
    case "workspace":
      return { hub: "connectors", sub: "workspace" };
    case "marketplace":
    case "connectors":
      return { hub: "connectors", sub: "marketplace" };
    case "overview":
    case "connect":
    case "":
      return { hub: "mcp", sub: "overview" };
    case "servers":
    case "tools":
      return { hub: "mcp", sub: "servers" };
    case "virtual":
      return { hub: "mcp", sub: "virtual" };
    case "registry":
      return { hub: "mcp", sub: "registry" };
    case "resources":
    case "prompts":
      return { hub: "mcp", sub: "resources" };
    case "playground":
    case "try":
      return { hub: "try", sub: "" };
    case "guardrails":
      return { hub: "security", sub: "guardrails" };
    case "approvals":
      return { hub: "security", sub: "approvals" };
    case "credentials":
      return { hub: "security", sub: "credentials" };
    case "clients":
      return { hub: "security", sub: "clients" };
    case "trust":
      return { hub: "security", sub: "trust" };
    case "calls":
      return { hub: "calls", sub: "" };
    case "analytics":
      return { hub: "calls", sub: "analytics" };
    default:
      return null;
  }
}

function SubTabLabel({ label, badgeCount }) {
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "center", gap: 0.75 }}
    >
      <span>{label}</span>
      {typeof badgeCount === "number" && badgeCount > 0 && (
        <Chip
          component="span"
          size="small"
          variant="outlined"
          color="warning"
          label={badgeCount}
          data-testid="approvals-pending-count"
        />
      )}
    </Box>
  );
}

SubTabLabel.propTypes = {
  label: PropTypes.string.isRequired,
  badgeCount: PropTypes.number,
};

// A sub-view switch inside one hub: the design-system segmented tabs, so the
// strip is one Tab stop, arrow keys / Home / End move between the enabled
// tabs (disabled ones are skipped) and Enter or Space opens the focused tab.
export function InnerPillSwitch({ items, value, onChange, ariaLabel }) {
  const selected = items.some((item) => item.id === value) ? value : false;

  return (
    <SegmentedTabs
      wrap
      value={selected}
      onChange={(_event, next) => onChange(next)}
      aria-label={ariaLabel}
      sx={{ alignSelf: "flex-start" }}
    >
      {items.map((item) => (
        <Tab
          key={item.id}
          value={item.id}
          disabled={Boolean(item.disabled)}
          data-testid={`hub-subtab-${item.id}`}
          label={
            <SubTabLabel label={item.label} badgeCount={item.badgeCount} />
          }
        />
      ))}
    </SegmentedTabs>
  );
}

InnerPillSwitch.propTypes = {
  items: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      badgeCount: PropTypes.number,
      disabled: PropTypes.bool,
    }),
  ).isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  ariaLabel: PropTypes.string,
};

export default function UnifiedMcpHubPanels({
  hub,
  sub,
  onSubChange,
  onViewCallLogs,
  gatewayId,
  mcpOff,
  pendingApprovals = 0,
}) {
  const [siemOpen, setSiemOpen] = useState(false);
  const bannerTitleId = useId();
  const { canEdit } = useGatewayAdmin();
  const gwCtx = useOptionalGatewayContext();
  const statusRead = useMCPStatus(gatewayId, { refetchOnMount: "always" });
  const {
    data: mcpStatus,
    isError: statusError,
    isLoading: statusLoading,
    isFetchedAfterMount,
    fetchStatus,
    isFetching: statusFetching,
    refetch: refetchStatus,
  } = statusRead;
  const { data: config, refetch: refetchConfig } = useGatewayConfig(gatewayId, {
    enabled: Boolean(gatewayId),
    meta: { errorHandled: true },
  });
  const mcpConfig = config ? config.mcp || {} : undefined;
  const hostedDeployment = isHostedDeployment({
    status: mcpStatus,
    gatewayHosted: gwCtx?.hosted,
    deploymentModeConfirmed: gwCtx?.deploymentModeConfirmed,
  });
  const hostedClosed = isHostedClosed({
    status: mcpStatus,
    isError: statusError,
    isLoading: statusLoading,
    gatewayHosted: gwCtx?.hosted,
    deploymentModeConfirmed: gwCtx?.deploymentModeConfirmed,
  });
  const verdict = mcpVerdict({
    status: mcpStatus,
    isError: statusError,
    mcpConfig,
    hosted: hostedDeployment,
    deploymentModeConfirmed: gwCtx?.deploymentModeConfirmed,
  });
  const {
    canTurnOff,
    isPending: togglePending,
    turnOffShown,
    turnOffError,
    openTurnOff,
    closeTurnOff,
    turnOn,
    turnOff,
  } = useMCPToggleActions({
    gatewayId,
    canEdit,
    mcpOff,
    statusError,
    mcpStatus,
    mcpConfig,
    verdict,
    refetchConfig,
    refetchStatus,
  });

  const statusFeatureRead = {
    data: mcpStatus,
    isError: statusError,
    isLoading: statusLoading,
  };
  const features = releaseFeatures(statusFeatureRead);
  // A failed background read keeps the tabs of the last good answer, so a form
  // that is open in one stays. Saving waits for the status (useMCPWriteHold).
  const tabFeatures = releaseFeatures({
    ...statusFeatureRead,
    isError: statusError && !mcpStatus,
  });
  const switchesOff = releaseSwitchesOff(statusFeatureRead);
  const { explorer: toolCallExplorer } = toolCallFeatures(statusFeatureRead);
  const clientOAuth = features.clientOAuth;
  const clientInstalls =
    !statusError && mcpStatus?.features?.client_installs === true;
  const shownSlugs = new Set(
    shownMCPTabs({
      clientOAuth,
      clientInstalls,
      toolCallExplorer,
      credentialVault: tabFeatures.credentialVault,
      virtualServers: tabFeatures.virtualServers,
      credentialVaultOff: switchesOff.credentialVault,
      virtualServersOff: switchesOff.virtualServers,
      runtimeOff: mcpOff,
    }).map((tab) => tab.slug),
  );
  const clientStatusKnown = isClientOAuthStatusKnown({
    isFetchedAfterMount,
    fetchStatus,
    statusError,
    mcpStatus,
  });
  const clientsBlocked = !(clientStatusKnown && clientOAuth);

  const tabProps = {
    gatewayId,
    ...(mcpOff ? { runtimeOff: true } : {}),
  };

  if (hub === "mcp") {
    const mcpSubTabs = MCP_SUB_TABS.filter(
      (item) => item.id !== "virtual" || shownSlugs.has("virtual"),
    );
    const activeSub = mcpSubTabs.some((t) => t.id === sub) ? sub : "overview";
    return (
      <Box
        data-testid="hub-panel-mcp"
        sx={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1.25,
          }}
        >
          <InnerPillSwitch
            ariaLabel="MCP Servers and Bundles sections"
            items={mcpSubTabs}
            value={activeSub}
            onChange={onSubChange}
          />
          {(verdict.label || canTurnOff) && (
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              {verdict.label && (
                <GatewayStatusChip tone={verdict.tone} label={verdict.label} />
              )}
              {canTurnOff && !hostedClosed && (
                <Button
                  variant="outlined"
                  onClick={openTurnOff}
                  disabled={togglePending}
                >
                  Turn off MCP
                </Button>
              )}
            </Box>
          )}
        </Box>

        <MCPStatusBanner
          status={mcpStatus}
          isError={statusError}
          mcpConfig={mcpConfig}
          onTurnOn={canEdit ? turnOn : undefined}
          turningOn={togglePending}
          onRetry={refetchStatus ? () => refetchStatus() : undefined}
          retrying={statusFetching}
          titleId={bannerTitleId}
        />

        {activeSub === "overview" && (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 3 }}>
            {hostedClosed ? (
              <RuntimeNotice hosted status={mcpStatus} />
            ) : (
              <>
                <OverviewTab {...tabProps} />
                <Divider />
                <Box
                  sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
                >
                  <Typography
                    component="h3"
                    typography="m3"
                    fontWeight="fontWeightMedium"
                    color="text.primary"
                  >
                    Connect MCP clients
                  </Typography>
                  <ConnectTab {...tabProps} />
                </Box>
              </>
            )}
          </Box>
        )}
        {activeSub === "servers" && <ServersTab {...tabProps} />}
        {activeSub === "virtual" && <VirtualServersTab {...tabProps} />}
        {activeSub === "registry" && <RegistryTab {...tabProps} />}
        {activeSub === "resources" && (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 3 }}>
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}>
              <Typography
                component="h3"
                typography="m3"
                fontWeight="fontWeightMedium"
                color="text.primary"
              >
                Resources
              </Typography>
              <ResourcesTab {...tabProps} />
            </Box>
            <Divider />
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}>
              <Typography
                component="h3"
                typography="m3"
                fontWeight="fontWeightMedium"
                color="text.primary"
              >
                Prompts
              </Typography>
              <PromptsTab {...tabProps} />
            </Box>
          </Box>
        )}
        <TurnOffMCPDialog
          open={turnOffShown}
          pending={Boolean(togglePending)}
          error={turnOffError}
          onCancel={closeTurnOff}
          onConfirm={turnOff}
        />
      </Box>
    );
  }

  if (hub === "try") {
    return (
      <Box data-testid="hub-panel-try" sx={{ minWidth: 0 }}>
        <PlaygroundTab gatewayId={gatewayId} active runtimeOff={mcpOff} />
      </Box>
    );
  }

  if (hub === "security") {
    const securitySubTabs = SECURITY_SUB_TABS.filter(
      (item) => item.id !== "credentials" || shownSlugs.has("credentials"),
    );
    const activeSub = securitySubTabs.some((t) => t.id === sub)
      ? sub
      : "guardrails";
    const securityItems = securitySubTabs.map((item) =>
      item.id === "approvals"
        ? { ...item, badgeCount: pendingApprovals }
        : item,
    );
    return (
      <Box
        data-testid="hub-panel-security"
        sx={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}
      >
        <InnerPillSwitch
          ariaLabel="Security and Approvals sections"
          items={securityItems}
          value={activeSub}
          onChange={onSubChange}
        />

        {activeSub === "guardrails" && <GuardrailsTab {...tabProps} />}
        {activeSub === "approvals" && <ApprovalsTab {...tabProps} />}
        {activeSub === "credentials" && <CredentialsTab {...tabProps} />}
        {activeSub === "clients" &&
          (clientsBlocked ? (
            <MCPClientsBlockedNotice
              clientStatusKnown={clientStatusKnown}
              canEdit={canEdit}
              fetchStatus={fetchStatus}
              statusError={statusError}
              unreachable={verdict.kind === "unreachable"}
              refetchStatus={refetchStatus}
            />
          ) : (
            <MCPClientsTab {...tabProps} />
          ))}
        {activeSub === "trust" && <TrustTab {...tabProps} />}
      </Box>
    );
  }

  if (hub === "calls") {
    const activeSub = CALLS_SUB_TABS.some((t) => t.id === sub)
      ? sub
      : "analytics";
    // While the export is off every SIEM route answers 404. A failed background
    // read keeps the last answer, so an open drawer and its form stay.
    const siemExport = mcpStatus?.features?.siem_export === true;
    return (
      <Box
        data-testid="hub-panel-calls"
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 1.75,
          minWidth: 0,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <InnerPillSwitch
            ariaLabel="Analytics and Tool Calls sections"
            items={CALLS_SUB_TABS}
            value={activeSub}
            onChange={onSubChange}
          />
          {siemExport && (
            <Button
              size="small"
              variant="outlined"
              startIcon={<GatewayIcon name="download" size={14} />}
              onClick={() => setSiemOpen(true)}
            >
              SIEM export
            </Button>
          )}
        </Box>
        {activeSub === "analytics" ? (
          <McpAnalyticsDashboard
            gatewayId={gatewayId}
            onViewCallLogs={onViewCallLogs}
          />
        ) : (
          <>
            {toolCallExplorer && (
              <Typography variant="body2" color="text.secondary">
                {canEdit
                  ? "Audit trail of MCP tool executions across your gateway."
                  : "Your own MCP tool calls."}
              </Typography>
            )}
            <ToolCallsTab {...tabProps} />
          </>
        )}
        <SiemExportDrawer
          open={siemOpen && siemExport}
          onClose={() => setSiemOpen(false)}
          hosted={hostedDeployment}
        />
      </Box>
    );
  }

  return null;
}

UnifiedMcpHubPanels.propTypes = {
  hub: PropTypes.string.isRequired,
  sub: PropTypes.string,
  onSubChange: PropTypes.func.isRequired,
  onViewCallLogs: PropTypes.func,
  gatewayId: PropTypes.string,
  mcpOff: PropTypes.bool,
  pendingApprovals: PropTypes.number,
};
