import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";
import { useLocation, useSearchParams } from "react-router-dom";
import { enqueueSnackbar } from "notistack";

import { GatewayEmptyState, GatewayFilterBar } from "../../components/frame";
import ConfirmDialog from "../../components/ConfirmDialog";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import {
  useMCPStatus,
  useMCPTools,
  useRemoveMCPServer,
} from "../hooks/useMCPConfig";
import { useMCPCredentials } from "../hooks/useMCPCredentials";
import {
  HOSTED_UNAVAILABLE_MESSAGE,
  HOSTED_UNAVAILABLE_TITLE,
  isHostedClosed,
  useOptionalGatewayContext,
} from "../hooks/hostedAvailability";
import FilterSelect from "../components/FilterSelect";
import McpIcon from "../components/McpIcon";
import { hasStoredCredential, stripSecrets } from "../utils";
import { catalogTag } from "../virtual/virtualServers";
import AddMCPServerDialog from "./AddMCPServerDialog";
import { REGISTRY_PREFILL_STATE } from "./registryPrefill";
import { removeServerMessage, virtualServersWith } from "./removeServer";
import ServerCatalog from "./ServerCatalog";
import ServerDrawer from "./ServerDrawer";
import ToolsGrid from "./ToolsGrid";
import { TOOL_STATS_COLUMNS } from "./toolStats";
import {
  MCP_RUNTIME_UNAVAILABLE,
  MCP_SAVED_SERVER_NOTICE,
} from "../runtimeStrings";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import {
  AUTH_FILTERS,
  STATUS_FILTERS,
  filterServers,
  serverRows,
} from "./catalog";

const EMPTY_FILTERS = { search: "", status: "", auth: "" };

// Where agents get the servers' tools, by the organization's saved access
// (resolveVirtualServer in the gateway's hook_vserver.go): the tools of the
// default virtual server at /mcp; with none, every server's under the access
// default "allow", except those added from the connector catalog; else none.
function toolReach(mcp) {
  const isDefault = (server) => server?.access?.default_for_org === true;
  if (Object.values(mcp?.virtual_servers || {}).some(isDefault)) {
    return "The organization's MCP endpoint serves the tools of its default virtual server. Agents get any other server's tools through a virtual server that includes it.";
  }
  if (mcp?.access?.default !== "allow") {
    return "The organization's MCP endpoint serves no tools by default. Agents get a server's tools through a virtual server that includes it, or at the endpoint once that virtual server is the Organization default.";
  }
  const reach =
    "Each server's tools reach agents as <server>__<tool> at the organization's MCP endpoint; virtual servers narrow them per agent.";
  return Object.values(mcp.servers || {}).some((server) => catalogTag(server))
    ? `${reach} Agents get a connector's tools through its own virtual server only.`
    : reach;
}

// The org's MCP servers as a catalog: a card per server with its health,
// auth and tools, filters for connection status and auth, a detail drawer,
// and the connect flow (Add server, with Test connection). A server's
// stored secret never reaches the page: the dialog gets its config with
// every secret removed, plus whether one is set.
const ServersTab = ({ gatewayId, runtimeOff = false }) => {
  const [searchParams, setSearchParams] = useSearchParams();
  const location = useLocation();
  const {
    data: config,
    isLoading: configLoading,
    isError,
    refetch,
  } = useGatewayConfig(gatewayId);
  const gwCtx = useOptionalGatewayContext();
  const {
    data: mcpStatus,
    isError: statusError,
    isLoading: statusLoading,
  } = useMCPStatus(gatewayId);
  const hostedClosed = isHostedClosed({
    status: mcpStatus,
    isError: statusError,
    isLoading: statusLoading,
    gatewayHosted: gwCtx?.hosted,
    deploymentModeConfirmed: gwCtx?.deploymentModeConfirmed,
  });
  const {
    data: mcpTools,
    isLoading: toolsLoading,
    isError: toolsError,
    refetch: refetchTools,
  } = useMCPTools(gatewayId, { enabled: !runtimeOff });
  // Adding, editing and removing a server write the org's gateway config:
  // Owner or Admin only (useGatewayAdmin). Reading stays open.
  const { canEdit } = useGatewayAdmin();

  const [filters, setFilters] = useState(EMPTY_FILTERS);
  const [openId, setOpenId] = useState(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editServer, setEditServer] = useState(null);
  // A registry entry's values for the add dialog (the Registry tab's "Use
  // this server"), kept while the dialog is open.
  const [prefill, setPrefill] = useState(null);
  // The server whose card's Remove was pressed; kept while the confirmation
  // closes, so its text does not change on the way out.
  const [removeId, setRemoveId] = useState(null);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const removeMutation = useRemoveMCPServer();
  // The vault is asked only when a server refers to a credential in it.
  // Without its answer a card still says "Stored credential", so a failed read
  // is not reported here.
  const usesVault =
    !runtimeOff &&
    Object.values(config?.mcp?.servers || {}).some(
      (server) => server?.credential?.credential_id,
    );
  const vaultRows = useMCPCredentials({
    gatewayId,
    enabled: usesVault,
    meta: { errorHandled: true },
  }).data?.rows;

  // A server's credential kind and header come from the vault's metadata,
  // never its value; without a vault they are read from its inline config.
  // While the status read fails, a card's health says the status is unknown,
  // as the banner does, not "Not connected".
  const rows = useMemo(
    () =>
      serverRows(config?.mcp, runtimeOff ? undefined : mcpStatus, vaultRows, {
        statusRead: !statusError,
        tools: mcpTools,
      }).map((row) =>
        runtimeOff
          ? {
              ...row,
              runtimeOff: true,
              toolCount: null,
              health:
                row.config?.enabled === false
                  ? row.health
                  : { tone: "neutral", label: MCP_RUNTIME_UNAVAILABLE },
            }
          : row,
      ),
    [config, mcpStatus, vaultRows, statusError, mcpTools, runtimeOff],
  );
  const shown = useMemo(() => filterServers(rows, filters), [rows, filters]);
  const open = rows.find((row) => row.id === openId) || null;
  const takenIds = useMemo(() => rows.map((row) => row.id), [rows]);

  const openAdd = () => {
    if (!canEdit || hostedClosed) return;
    setEditServer(null);
    setPrefill(null);
    setDialogOpen(true);
  };

  // ?add=1 (the Overview's "Add server", or the Registry's "Use this server"
  // with the entry in the navigation state) opens the add dialog once, for
  // an Owner or Admin.
  const wantsAdd = searchParams.get("add") === "1";
  const registryEntry = location.state?.[REGISTRY_PREFILL_STATE] || null;
  useEffect(() => {
    if (!wantsAdd) return;
    if (canEdit && !hostedClosed) {
      setEditServer(null);
      setPrefill(registryEntry);
      setDialogOpen(true);
    }
    const next = new URLSearchParams(searchParams);
    next.delete("add");
    setSearchParams(next, { replace: true });
  }, [
    wantsAdd,
    searchParams,
    setSearchParams,
    canEdit,
    hostedClosed,
    registryEntry,
  ]);

  // Saving under an ID the org already has would replace that server, so a
  // registry entry whose ID is taken leaves the ID for the user to choose.
  const prefillIdTaken = Boolean(
    prefill?.serverId && rows.some((row) => row.id === prefill.serverId),
  );
  const dialogPrefill = useMemo(
    () => (prefill && prefillIdTaken ? { ...prefill, serverId: "" } : prefill),
    [prefill, prefillIdTaken],
  );

  const openEdit = (row) => {
    if (!canEdit) return;
    setPrefill(null);
    setEditServer({
      serverId: row.id,
      config: stripSecrets(row.config),
      hasCredential: hasStoredCredential(row.config),
      storedHeader: row.auth.header,
    });
    setDialogOpen(true);
  };

  const askRemove = (row) => {
    if (!canEdit) return;
    setRemoveId(row.id);
    setConfirmRemove(true);
  };

  const remove = () => {
    if (!canEdit || !confirmRemove || removeMutation.isPending) return;
    const serverId = removeId;
    removeMutation.mutate(
      { gatewayId, serverId },
      {
        onSuccess: () => {
          enqueueSnackbar(`Server "${serverId}" removed`, {
            variant: "success",
          });
          setConfirmRemove(false);
          if (openId === serverId) setOpenId(null);
        },
        // useRemoveMCPServer toasts the failure with the server's reason.
        onError: () => setConfirmRemove(false),
      },
    );
  };

  const closeDialog = () => {
    setDialogOpen(false);
    setEditServer(null);
    setPrefill(null);
  };

  const set = (key) => (value) =>
    setFilters((prev) => ({ ...prev, [key]: value }));
  const filtered = Boolean(filters.search || filters.status || filters.auth);
  const empty = !configLoading && !isError && rows.length === 0;

  let body;
  if (isError) {
    body = (
      <GatewayEmptyState
        variant="error"
        icon="monitoring"
        title="Servers could not be loaded"
        description="The organization's gateway config did not load. Try again."
        actionLabel="Try again"
        onAction={() => refetch?.()}
      />
    );
  } else if (configLoading) {
    body = (
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr", lg: "1fr 1fr 1fr" },
          gap: 1.5,
        }}
      >
        {[0, 1, 2].map((key) => (
          <Skeleton key={key} variant="rounded" height={132} />
        ))}
      </Box>
    );
  } else if (hostedClosed && empty) {
    body = (
      <GatewayEmptyState
        icon="mcp"
        title={HOSTED_UNAVAILABLE_TITLE}
        description={HOSTED_UNAVAILABLE_MESSAGE}
      />
    );
  } else if (empty) {
    body = (
      <GatewayEmptyState
        icon="mcp"
        title="No MCP servers yet"
        description={
          runtimeOff
            ? MCP_SAVED_SERVER_NOTICE
            : "Add an MCP server's URL. The gateway connects to it, serves its tools to your agents through one endpoint and records every call."
        }
        actionLabel={canEdit ? "Add server" : undefined}
        onAction={canEdit ? openAdd : undefined}
      />
    );
  } else if (shown.length === 0 && filtered) {
    body = (
      <GatewayEmptyState
        variant="no-results"
        title="No servers match"
        actionLabel="Clear filters"
        onAction={() => setFilters(EMPTY_FILTERS)}
      />
    );
  } else {
    body = (
      <ServerCatalog
        rows={shown}
        onOpen={setOpenId}
        onEdit={openEdit}
        onRemove={askRemove}
        canEdit={canEdit}
      />
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      {!empty && !isError && (
        <GatewayFilterBar
          search={filters.search}
          onSearchChange={set("search")}
          searchPlaceholder="Search servers"
          actions={
            !hostedClosed ? (
              <GatewayAdminOnly allowed={canEdit}>
                <Button
                  variant="contained"
                  color="primary"
                  startIcon={<McpIcon name="plus" size={16} />}
                  onClick={openAdd}
                  disabled={!canEdit}
                >
                  Add server
                </Button>
              </GatewayAdminOnly>
            ) : undefined
          }
        >
          <FilterSelect
            label="Status"
            value={filters.status}
            onChange={set("status")}
            options={STATUS_FILTERS}
            allLabel="All statuses"
          />
          <FilterSelect
            label="Auth"
            value={filters.auth}
            onChange={set("auth")}
            options={AUTH_FILTERS}
            allLabel="All auth types"
          />
        </GatewayFilterBar>
      )}

      {body}

      {!empty && !isError && !configLoading && (
        <Typography typography="s2" color="text.secondary">
          {runtimeOff
            ? MCP_SAVED_SERVER_NOTICE
            : `${shown.length} of ${rows.length} ${rows.length === 1 ? "server" : "servers"}. ${toolReach(config?.mcp)}`}
        </Typography>
      )}

      {(runtimeOff || !empty) && !isError && (
        <Box sx={{ mt: 1 }}>
          <ToolsGrid
            runtimeOff={runtimeOff}
            tools={mcpTools || []}
            isLoading={toolsLoading}
            isError={toolsError}
            onRetry={refetchTools ? () => refetchTools() : undefined}
            // A saved list (MCP off) keeps no current stats.
            statsColumns={runtimeOff ? undefined : TOOL_STATS_COLUMNS}
          />
        </Box>
      )}

      <ServerDrawer
        runtimeOff={runtimeOff}
        row={open}
        usedBy={open ? virtualServersWith(config?.mcp, open.id) : []}
        tools={mcpTools || []}
        toolsLoading={toolsLoading}
        toolsError={toolsError}
        onRetryTools={refetchTools ? () => refetchTools() : undefined}
        gatewayId={gatewayId}
        onClose={() => setOpenId(null)}
        onEdit={openEdit}
        canEdit={canEdit}
      />

      <AddMCPServerDialog
        runtimeOff={runtimeOff}
        canEdit={canEdit}
        open={dialogOpen}
        onClose={closeDialog}
        gatewayId={gatewayId}
        editServer={editServer}
        prefill={dialogPrefill}
        takenIds={takenIds}
      />

      <ConfirmDialog
        open={confirmRemove}
        onClose={() => setConfirmRemove(false)}
        onConfirm={remove}
        title="Remove server?"
        showClose
        message={removeServerMessage(
          removeId,
          virtualServersWith(config?.mcp, removeId),
        )}
        confirmLabel="Remove server"
        confirmColor="error"
        isLoading={removeMutation.isPending}
      />
    </Box>
  );
};

ServersTab.propTypes = {
  runtimeOff: PropTypes.bool,
  gatewayId: PropTypes.string,
};

export default ServersTab;
