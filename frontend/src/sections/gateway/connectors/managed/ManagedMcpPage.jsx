import React, { Suspense, lazy, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";
import { Helmet } from "react-helmet-async";
import { enqueueSnackbar } from "notistack";

import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import {
  GatewayEmptyState,
  GatewayPageFrame,
} from "../../components/frame";
import { GatewayIcon } from "../../shell/gateway-icons";
import { useGatewayContext } from "../../context/useGatewayContext";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { useMCPStatus } from "../../mcp/hooks/useMCPConfig";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { snippetBaseUrl } from "../../utils/snippetBaseUrl";
import { serverStartTarget } from "../connect-flow";
import {
  useConnectorCatalog,
  useDisconnectAccount,
  useRemoveConnector,
} from "../hooks/useConnectorCatalog";
import { useManagedMcp } from "../hooks/useManagedMcp";
import { useMyConnections, useStartConnect } from "../hooks/useMyConnections";
import { useQuickConnect } from "../hooks/useQuickConnect";
import { orgRemovalScope } from "../components/disconnect-losses";
import BrandedRedirectOverlay from "../components/BrandedRedirectOverlay";
import DisconnectLosses from "../components/DisconnectLosses";
import ManagedMcpAccountCard from "./ManagedMcpAccountCard";
import ManagedMcpEndpointCard from "./ManagedMcpEndpointCard";
import ManagedMcpHeader from "./ManagedMcpHeader";
import ManagedMcpInstallTabs from "./ManagedMcpInstallTabs";
import ManagedMcpToolsPanel from "./ManagedMcpToolsPanel";

const GatewayAdminNotice = lazy(
  () => import("../../components/GatewayAdminNotice"),
);

export default function ManagedMcpPage() {
  const { appId } = useParams();
  const navigate = useNavigate();
  const { gatewayId, gateway } = useGatewayContext();
  const { canEdit: canManage } = useGatewayAdmin();
  const { currentOrganizationId: orgId } = useOrganization();
  const { user } = useSafeAuthContext();
  const viewerId = user?.id;

  const statusRead = useMCPStatus(gatewayId);
  const configRead = useGatewayConfig(gatewayId);
  const clientOAuthEnabled =
    statusRead.data?.features?.client_oauth !== false &&
    configRead.data?.mcp?.client_oauth_enabled !== false;

  const catalogRead = useConnectorCatalog({
    gatewayId,
    orgId,
    viewerId,
    upstreamOAuth: statusRead.data?.features?.upstream_oauth === true,
    k2Apps: statusRead.data?.features?.k2_apps === true,
  });
  const ownRead = useMyConnections({
    gatewayId,
    orgId,
    viewerId,
    enabled: statusRead.data?.features?.upstream_oauth === true,
  });

  const catalogApp = useMemo(
    () =>
      (catalogRead.data?.apps || []).find(
        (entry) =>
          entry.id === appId ||
          entry.canonicalId === appId ||
          entry.variantIds?.includes(appId),
      ) || null,
    [appId, catalogRead.data?.apps],
  );
  const catalogServer = catalogApp?.servers?.[0] || null;
  const snippetBase = useMemo(
    () => snippetBaseUrl(gateway?.baseUrl),
    [gateway?.baseUrl],
  );

  const managedRead = useManagedMcp(appId, {
    gatewayId,
    catalogApp,
    ownRows: Array.isArray(ownRead.data) ? ownRead.data : [],
    baseUrl: snippetBase?.kind === "configured" ? snippetBase.url : "",
    clientOAuthEnabled,
  });
  const managed = managedRead.managed;

  const serverId = managed?.server_id || catalogServer?.server_id || appId;
  const startScope = useMemo(
    () => JSON.stringify([orgId, viewerId, gatewayId, appId, serverId]),
    [orgId, viewerId, gatewayId, appId, serverId],
  );
  const { start: startOAuth, pending: startingOAuth } = useStartConnect(
    startScope,
    serverId,
  );
  const disconnectAccount = useDisconnectAccount();
  const removeConnector = useRemoveConnector(gatewayId);

  const [actionError, setActionError] = useState(null);
  const [confirmDisconnectOpen, setConfirmDisconnectOpen] = useState(false);

  const {
    quickConnect,
    connectingAppId,
    redirectingApp,
    dismissRedirectOverlay,
  } = useQuickConnect(gatewayId, {
    onConnected: ({ app, result }) => {
      const msg =
        result?.gateway_synced === false
          ? `${app.name}: Saved, waiting for gateway.`
          : `${app.name} connected and ready.`;
      enqueueSnackbar(msg, { variant: "success" });
      managedRead.refetch();
    },
    onRequiresInput: ({ app }) => {
      navigate(
        `${paths.dashboard.gateway.connectors}?app=${encodeURIComponent(app.id)}`,
      );
    },
    onError: ({ message }) => {
      setActionError(message);
    },
  });

  const handleReconnect = async () => {
    setActionError(null);
    const ownRow = Array.isArray(ownRead.data)
      ? ownRead.data.find((row) => row.server_id === serverId)
      : null;
    const offeredUrl = catalogServer?.start_url ?? ownRow?.start_url;
    const validStart = serverStartTarget(offeredUrl, serverId);
    if (validStart) {
      try {
        await startOAuth({ server_id: serverId, start_url: validStart }, null, {
          mode:
            managed?.connection?.scope === "workspace" ? "shared" : undefined,
        });
        return;
      } catch (err) {
        setActionError(
          err?.message ||
            `Could not reconnect ${managed?.app?.name || appId}.`,
        );
        return;
      }
    }
    const targetApp = catalogApp || {
      id: managed?.app?.id || appId,
      name: managed?.app?.name || appId,
    };
    await quickConnect(targetApp, {
      scope: managed?.connection?.scope || "personal",
      returnTo: paths.dashboard.gateway.connectorDetail(appId),
    });
  };

  const removalAction = useMemo(() => {
    if (!managed) return null;
    if (catalogApp) {
      const computed = orgRemovalScope(catalogApp, {
        rawApp: catalogApp,
        ownRead,
      });
      if (computed) return computed;
    }
    return {
      title: `Disconnect ${managed.app.name}?`,
      confirm: `Disconnect ${managed.app.name}`,
      label: "Disconnect",
      actionClass: "everyone",
      serverIds: [managed.server_id || appId],
      examples: [],
      signIn: Boolean(managed.connection?.can_reconnect),
    };
  }, [appId, catalogApp, managed, ownRead]);

  const handleConfirmDisconnect = async () => {
    if (!managed) return;
    setActionError(null);
    setConfirmDisconnectOpen(false);

    // If user is disconnecting only their personal account and isn't removing
    // the org server, follow account disconnect_url when available.
    const ownRow = Array.isArray(ownRead.data)
      ? ownRead.data.find((row) => row.server_id === serverId)
      : null;
    if (
      !canManage &&
      managed.connection?.scope === "personal" &&
      ownRow?.disconnect_url
    ) {
      try {
        await disconnectAccount.mutateAsync({ url: ownRow.disconnect_url });
        enqueueSnackbar(`${managed.app.name} account disconnected.`, {
          variant: "info",
        });
        managedRead.refetch();
      } catch (err) {
        setActionError(
          err?.message || `Could not disconnect ${managed.app.name}.`,
        );
      }
      return;
    }

    try {
      await removeConnector.mutateAsync({
        appId: managed.app.id,
        actionClass: removalAction?.actionClass || "everyone",
        serverIds: removalAction?.serverIds || [managed.server_id || appId],
        orgId,
        viewer: viewerId,
      });
      enqueueSnackbar(`${managed.app.name} disconnected.`, { variant: "info" });
      navigate(paths.dashboard.gateway.connectors, { replace: true });
    } catch (err) {
      setActionError(
        err?.message || `Could not disconnect ${managed.app.name}.`,
      );
    }
  };

  const pageTitle = managed
    ? `${managed.app.name} MCP`
    : catalogApp
      ? `${catalogApp.name} MCP`
      : `${appId || "Connector"} MCP`;

  if (managedRead.isLoading) {
    return (
      <GatewayPageFrame
        title={pageTitle}
        documentTitle={`${pageTitle} | Future AGI`}
        back={{
          href: paths.dashboard.gateway.connectors,
          label: "Connectors & MCP",
        }}
        testId="managed-mcp-page"
      >
        <ContentSkeleton
          variant="rows"
          rows={6}
          label="Loading MCP server"
          role="status"
        />
      </GatewayPageFrame>
    );
  }

  if (managedRead.isError) {
    return (
      <GatewayPageFrame
        title={pageTitle}
        documentTitle={`${pageTitle} | Future AGI`}
        back={{
          href: paths.dashboard.gateway.connectors,
          label: "Connectors & MCP",
        }}
        testId="managed-mcp-page"
      >
        <GatewayEmptyState
          icon="integrations"
          variant="error"
          title="Could not load this MCP server"
          titleComponent="h2"
          description="Try loading the managed MCP page again."
          actionLabel="Try again"
          onAction={() => managedRead.refetch()}
        />
      </GatewayPageFrame>
    );
  }

  if (managedRead.notConnected || !managed) {
    const missingName = catalogApp?.name || appId || "This connector";
    return (
      <GatewayPageFrame
        title={pageTitle}
        documentTitle={`${pageTitle} | Future AGI`}
        back={{
          href: paths.dashboard.gateway.connectors,
          label: "Connectors & MCP",
        }}
        testId="managed-mcp-page"
      >
        <Box data-testid="managed-mcp-not-connected">
          <GatewayEmptyState
            icon="integrations"
            title={`${missingName} is not connected yet`}
            titleComponent="h2"
            description={`Connect ${missingName} from the Connectors catalog to activate your dedicated Future AGI MCP endpoint.`}
            actionLabel={
              canManage && catalogApp
                ? `Connect ${missingName}`
                : "Back to Connectors"
            }
            onAction={() => {
              if (canManage && catalogApp) {
                quickConnect(catalogApp, {
                  returnTo: paths.dashboard.gateway.connectorDetail(appId),
                });
              } else {
                navigate(paths.dashboard.gateway.connectors);
              }
            }}
          />
        </Box>
        {redirectingApp && (
          <BrandedRedirectOverlay
            app={redirectingApp.app}
            authorizeUrl={redirectingApp.authorizeUrl}
            onCancel={dismissRedirectOverlay}
          />
        )}
      </GatewayPageFrame>
    );
  }

  const reconnecting =
    Boolean(startingOAuth) || connectingAppId === managed.app.id;
  const disconnecting =
    removeConnector.isPending || disconnectAccount.isPending;

  return (
    <Box
      data-testid="managed-mcp-page"
      sx={{
        flex: 1,
        minHeight: 0,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        p: 2,
      }}
    >
      <Helmet>
        <title>{`${managed.app.name} MCP | Future AGI`}</title>
      </Helmet>

      <Link
        component={RouterLink}
        href={paths.dashboard.gateway.connectors}
        underline="none"
        data-testid="managed-mcp-back-link"
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: 0.5,
          alignSelf: "flex-start",
          typography: "s2",
          fontWeight: 500,
          color: "text.secondary",
          "&:hover": { color: "text.primary" },
        }}
      >
        <GatewayIcon name="back" size={14} />
        Connectors &amp; MCP
      </Link>

      <ManagedMcpHeader
        app={managed.app}
        catalogApp={catalogApp}
        posture={managed.posture}
        connectionState={managed.connection?.state}
        gatewaySynced={managed.gateway_synced}
        toolsCount={managed.tools.length}
      />

      <Suspense fallback={null}>
        <GatewayAdminNotice />
      </Suspense>

      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "minmax(0, 1fr)",
            lg: "minmax(0, 1.75fr) minmax(320px, 1fr)",
          },
          gap: 2,
          alignItems: "start",
          minWidth: 0,
        }}
      >
        {/* Main column: Per-app endpoint, 1-click AI client install tabs, tools & policies */}
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: 2,
            minWidth: 0,
          }}
        >
          <ManagedMcpEndpointCard
            appName={managed.app.name}
            appId={managed.app.id}
            endpoint={managed.endpoint}
            baseUrl={
              snippetBase?.kind === "configured" ? snippetBase.url : undefined
            }
            gatewaySynced={managed.gateway_synced}
          />

          <ManagedMcpInstallTabs
            appName={managed.app.name}
            appId={managed.app.id}
            endpoint={managed.endpoint}
            baseUrl={
              snippetBase?.kind === "configured" ? snippetBase.url : undefined
            }
          />

          <ManagedMcpToolsPanel
            app={managed.app}
            catalogApp={catalogApp}
            catalogServer={catalogServer}
            tools={managed.tools}
            connectionScope={managed.connection?.scope}
            gatewayId={gatewayId}
            canManage={canManage}
            onSignIn={handleReconnect}
            startingSignIn={reconnecting}
          />
        </Box>

        {/* Right rail: Account & scopes + Future AGI governance assurances */}
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: 2,
            minWidth: 0,
          }}
        >
          <ManagedMcpAccountCard
            app={managed.app}
            catalogApp={catalogApp}
            catalogServer={catalogServer}
            posture={managed.posture}
            connection={managed.connection}
            requestedScopes={managed.requested_scopes}
            gatewaySynced={managed.gateway_synced}
            canManage={canManage}
            reconnecting={reconnecting}
            disconnecting={disconnecting}
            actionError={actionError}
            onReconnect={handleReconnect}
            onDisconnect={() => setConfirmDisconnectOpen(true)}
            ownRead={ownRead}
          />

          <Box
            component="section"
            aria-label="Future AGI governance"
            data-testid="managed-mcp-governance-card"
            sx={{
              p: 2,
              borderRadius: 1.5,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
              display: "flex",
              flexDirection: "column",
              gap: 1.25,
            }}
          >
            <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
              <Iconify
                icon="solar:shield-check-bold"
                width={16}
                sx={{ color: "primary.main" }}
              />
              <Typography
                component="h2"
                typography="s1"
                fontWeight="fontWeightSemiBold"
                color="text.primary"
              >
                Protected by Future AGI Gateway
              </Typography>
            </Box>
            <Typography typography="s3" color="text.secondary">
              Every tool call to {managed.app.name} MCP is authenticated,
              policy-checked, and logged with full latency and approval trails.
            </Typography>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              component={RouterLink}
              href={`${paths.dashboard.gateway.connectors}?hub=calls&sub=logs&connector_id=${encodeURIComponent(managed.app.id)}`}
              startIcon={<Iconify icon="solar:list-check-linear" width={14} />}
              sx={{ alignSelf: "flex-start" }}
            >
              Inspect tool call logs
            </Button>
          </Box>
        </Box>
      </Box>

      {removalAction && (
        <DisconnectLosses
          open={confirmDisconnectOpen}
          app={catalogApp || { name: managed.app.name, servers: [] }}
          action={removalAction}
          gatewayId={gatewayId}
          onClose={() => setConfirmDisconnectOpen(false)}
          onConfirm={handleConfirmDisconnect}
        />
      )}

      {redirectingApp && (
        <BrandedRedirectOverlay
          app={redirectingApp.app}
          authorizeUrl={redirectingApp.authorizeUrl}
          onCancel={dismissRedirectOverlay}
        />
      )}

      <Box
        aria-hidden="true"
        data-clearance="floating-button"
        sx={{ flexShrink: 0, height: "108px" }}
      />
    </Box>
  );
}
