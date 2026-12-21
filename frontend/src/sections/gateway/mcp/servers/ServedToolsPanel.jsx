import { useMCPReleaseFeatures } from "../hooks/useMCPReleaseFeatures";
import { NOT_AVAILABLE_IN_DEPLOYMENT } from "src/sections/omega/shell/agent-infrastructure-nav";
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import ContentSkeleton from "src/components/content-skeleton";
import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
} from "../../components/frame";
import { useApiKeys } from "../../keys/hooks/useApiKeys";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { isGatewayControlHidden } from "../../shell/page-status";
import {
  isServedToolsRouteMissing,
  useMCPServedTools,
} from "../hooks/useMCPServedTools";
import FilterSelect from "../components/FilterSelect";
import SectionTitle from "../components/SectionTitle";
import {
  CONNECTOR_NOT_ON_ORG_DEFAULT,
  CONNECTOR_NO_VIRTUAL_SERVERS,
  connectorNoOwnVirtualServer,
} from "./connectorKeyAccess";

const columns = [
  { field: "name", headerName: "Served name", flex: 1, minWidth: 180 },
  {
    field: "upstream_name",
    headerName: "Original name",
    flex: 1,
    minWidth: 150,
  },
];
const compare = (a, b) => (a < b ? -1 : a > b ? 1 : 0);

function identityOf(tool) {
  const id = tool.identity;
  if (
    !["composio", "pipedream"].includes(id?.platform) ||
    id.source !== "from server configuration" ||
    !id.toolkit_slug ||
    !id.toolkit_name
  ) {
    return { key: "other", label: "Other", platform: "other" };
  }
  return {
    key: `${id.platform}/${id.toolkit_slug}`,
    label: id.toolkit_name,
    platform: id.platform,
  };
}

// Whether the org config has the virtual server the connector catalog wrote
// for serverId: the one under the server's own id that has it as a member.
function hasOwnVirtualServer(config, serverId) {
  const members = config?.mcp?.virtual_servers?.[serverId]?.members;
  return Array.isArray(members) && members.includes(serverId);
}

// Both the server drawer and catalogue use this runtime read. The server
// selector is a context, not a client-side approximation of access policy.
export default function ServedToolsPanel({
  gatewayId,
  serverId,
  virtualServer,
}) {
  const [selectedVS, setSelectedVS] = useState("");
  const [keyId, setKeyId] = useState("");
  const [search, setSearch] = useState("");
  const [toolkit, setToolkit] = useState("");
  const navigate = useNavigate();
  const features = useMCPReleaseFeatures(gatewayId);
  // The filter stays while the status loads or fails; a virtual-server
  // switch that is off keeps it, disabled with the deployment's line, on the
  // org default view (no ?vs= is sent).
  const virtualServers =
    features.shown?.virtualServers ?? features.virtualServers;
  const virtualServersOff = features.off?.virtualServers === true;
  const servedToolsHidden = isGatewayControlHidden("mcpServedTools");
  const vs = virtualServers ? virtualServer || selectedVS : "";
  const { data, isPending, isError, error, refetch } = useMCPServedTools(
    gatewayId,
    vs,
    keyId,
    serverId,
  );
  const routeUnavailable =
    servedToolsHidden || (isError && isServedToolsRouteMissing(error));
  const { data: keys, isError: keysError } = useApiKeys(
    servedToolsHidden ? undefined : gatewayId,
    {
      meta: { errorHandled: true },
    },
  );
  const { data: config } = useGatewayConfig(
    servedToolsHidden || virtualServer ? undefined : gatewayId,
  );
  const servers = Object.entries(config?.mcp?.virtual_servers || {})
    .filter(
      ([, value]) =>
        !serverId ||
        value.members?.some((member) => member.split("@")[0] === serverId),
    )
    .map(([slug, value]) => ({
      value: value.id || slug,
      label: value.title || slug,
    }))
    .sort((a, b) => compare(a.label, b.label));
  const own = useMemo(() => data || [], [data]);
  // A new organization has no MCP access setting, so its access default is
  // Deny. Until a virtual server is the Organization default, the default
  // endpoint serves no tools, except to a key bound to a virtual server.
  const defaultEndpointServesNone =
    !vs &&
    !keyId &&
    Boolean(config) &&
    config.mcp?.access?.default !== "allow" &&
    !Object.values(config.mcp?.virtual_servers || {}).some(
      (value) => value?.access?.default_for_org === true,
    );
  const canOpenVirtualServers = virtualServers && !virtualServersOff;
  // A server added from the connector catalog (the connector drawer passes
  // its virtual server) is never served by the organization's access
  // default, so on Org default an empty list says where its tools are.
  const catalogServer =
    Boolean(virtualServer) ||
    Boolean(config?.mcp?.servers?.[serverId]?.catalog_ref);
  const catalogLine = virtualServersOff
    ? CONNECTOR_NO_VIRTUAL_SERVERS
    : virtualServer || hasOwnVirtualServer(config, serverId)
      ? CONNECTOR_NOT_ON_ORG_DEFAULT
      : connectorNoOwnVirtualServer(serverId);
  const groups = useMemo(() => {
    const grouped = new Map();
    for (const tool of own) {
      const id = identityOf(tool);
      if (!grouped.has(id.key)) grouped.set(id.key, { ...id, tools: [] });
      const group = grouped.get(id.key);
      // Different display labels for one slug must not make ordering depend
      // on the upstream list order. Identity remains platform + slug.
      if (compare(id.label, group.label) < 0) group.label = id.label;
      group.tools.push(tool);
    }
    return [...grouped.values()]
      .sort((a, b) => {
        if (a.key === "other") return 1;
        if (b.key === "other") return -1;
        return compare(a.label, b.label) || compare(a.key, b.key);
      })
      .map((group) => ({
        ...group,
        tools: group.tools.sort((a, b) => compare(a.name, b.name)),
      }));
  }, [own]);
  const term = search.trim().toLowerCase();
  const shown = groups
    .filter((group) => !toolkit || group.key === toolkit)
    .map((group) => ({
      ...group,
      tools: group.tools.filter(
        (tool) =>
          !term ||
          `${group.label} ${group.key} ${tool.name} ${tool.upstream_name}`
            .toLowerCase()
            .includes(term),
      ),
    }))
    .filter((group) => group.tools.length);

  return (
    <Box
      component="section"
      aria-label="Live served tools"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      <SectionTitle
        title={`Served tools${!routeUnavailable && !isPending && !isError ? ` (${own.length})` : ""}`}
        note={
          vs
            ? "Served by this virtual server; select a key to apply its ACL."
            : virtualServersOff && !virtualServer
              ? "Served through the organization's default endpoint."
              : "Served through the organization's default endpoint; select a virtual server to inspect its view."
        }
      />
      <GatewayFilterBar
        search={search}
        onSearchChange={setSearch}
        searchPlaceholder="Search served tools"
      >
        {virtualServersOff && !virtualServer ? (
          <FilterSelect
            label="Virtual server"
            value=""
            onChange={setSelectedVS}
            options={[]}
            allLabel={NOT_AVAILABLE_IN_DEPLOYMENT}
            disabled
          />
        ) : (
          virtualServers &&
          !virtualServer && (
            <FilterSelect
              label="Virtual server"
              value={selectedVS}
              onChange={setSelectedVS}
              options={servers}
              allLabel="Org default"
            />
          )
        )}
        <FilterSelect
          label="As seen by key"
          value={keyId}
          onChange={setKeyId}
          options={(keys || [])
            .filter((key) => key.gatewayKeyId && key.status === "active")
            .map((key) => ({
              value: key.gatewayKeyId,
              label: key.name || key.gatewayKeyId,
            }))}
          allLabel="No key restriction"
        />
        <FilterSelect
          label="Group"
          value={toolkit}
          onChange={setToolkit}
          options={groups.map((group) => ({
            value: group.key,
            label:
              group.platform === "other"
                ? group.label
                : `${group.label} — from server configuration`,
          }))}
          allLabel="All groups"
        />
      </GatewayFilterBar>
      {keysError && (
        <Alert severity="warning">
          Keys could not be loaded. The current context has not changed.
        </Alert>
      )}
      {routeUnavailable ? (
        <GatewayEmptyState
          title="Live served tools unavailable"
          description="This deployment does not serve the live served-tools endpoint."
        />
      ) : isError ? (
        <Alert
          severity="error"
          action={
            <Button variant="outlined" size="small" onClick={() => refetch()}>
              Try again
            </Button>
          }
        >
          Served tools could not be loaded. No inventory fallback is shown.
          Check the virtual server and key, then try again.
        </Alert>
      ) : isPending ? (
        <ContentSkeleton variant="rows" rows={3} label="Loading served tools" />
      ) : own.length === 0 && !vs && catalogServer ? (
        <GatewayEmptyState
          title="No tools served"
          description={catalogLine}
          actionLabel={
            canOpenVirtualServers ? "Open virtual servers" : undefined
          }
          onAction={
            canOpenVirtualServers
              ? () => navigate(`${paths.dashboard.gateway.mcp}?tab=virtual`)
              : undefined
          }
        />
      ) : own.length === 0 && defaultEndpointServesNone ? (
        <GatewayEmptyState
          title="No tools on the default endpoint yet"
          description={
            canOpenVirtualServers
              ? "To serve this server's tools on /mcp, set a virtual server that includes it as the Organization default."
              : "Clients that connect to /mcp get no tools. The organization's access default is Deny, and virtual servers are not available in this deployment."
          }
          actionLabel={
            canOpenVirtualServers ? "Open virtual servers" : undefined
          }
          onAction={
            canOpenVirtualServers
              ? () => navigate(`${paths.dashboard.gateway.mcp}?tab=virtual`)
              : undefined
          }
        />
      ) : own.length === 0 ? (
        <GatewayEmptyState
          title="No tools served"
          description="This context currently lists no tools from this server. Search-mode virtual servers list gateway search tools, not individual upstream tools."
        />
      ) : shown.length === 0 ? (
        <GatewayEmptyState
          variant="no-results"
          title="No served tools match"
          actionLabel="Clear filters"
          onAction={() => {
            setSearch("");
            setToolkit("");
          }}
        />
      ) : (
        shown.map((group) => (
          <Box key={group.key}>
            <SectionTitle
              title={`${group.label} (${group.tools.length})`}
              component="h3"
              note={
                group.platform === "other"
                  ? "No unambiguous group from server configuration; tool names alone do not establish identity."
                  : `${group.platform} — from server configuration`
              }
            />
            <GatewayGrid
              rowData={group.tools}
              columnDefs={columns}
              getRowId={({ data: row }) => row.name}
              stateKey={`mcp-served-${group.key}`}
              // A group is listed only with tools in it: AG Grid's "No Rows
              // To Show" would sit beside them while the grid lays them out.
              suppressNoRowsOverlay
              height={Math.min(
                360,
                Math.max(160, group.tools.length * 40 + 42),
              )}
            />
          </Box>
        ))
      )}
      {!isPending && !isError && (
        <Typography typography="s2" color="text.secondary">
          This is tools/list availability, not proof that credentials or a tool
          execution will succeed.
        </Typography>
      )}
    </Box>
  );
}
ServedToolsPanel.propTypes = {
  gatewayId: PropTypes.string,
  serverId: PropTypes.string,
  virtualServer: PropTypes.string,
};
