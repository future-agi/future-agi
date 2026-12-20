import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayStatusChip,
} from "../../components/frame";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { useGatewayContext } from "../../context/useGatewayContext";
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { reachableGatewayUrl } from "../../utils/gatewayEndpoint";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { useApiKeys } from "../../keys/hooks/useApiKeys";
import { useMCPStatus, useMCPTools } from "../hooks/useMCPConfig";
import useCardLayout from "../../components/useCardLayout";
import StackedCardsSkeleton from "../../components/StackedCardsSkeleton";
import StackedRowCards from "../../components/StackedRowCards";
import McpIcon from "../components/McpIcon";
import { mcpVerdict } from "../MCPStatusBanner";
import VirtualServerDrawer from "./VirtualServerDrawer";
import ToolInventoryNotice from "./ToolInventoryNotice";
import {
  accessSummary,
  connectorServerIds,
  mcpEndpoint,
  ruleDeniedNote,
  trustedServerIds,
  virtualServerRows,
  virtualServerStatus,
} from "./virtualServers";

// Long names, server lists, access summaries and endpoints wrap onto a
// second line rather than being cut, and the headers wrap the same way.
const WRAP = {
  wrapText: true,
  autoHeight: true,
  cellStyle: {
    lineHeight: "20px",
    paddingTop: 10,
    paddingBottom: 10,
    overflowWrap: "anywhere",
  },
};
const DEFAULT_COL_DEF = { wrapHeaderText: true, autoHeaderHeight: true };

// A virtual server with no member servers serves no tools: say so, rather
// than leave the cell blank.
const membersLabel = (members) =>
  members.length ? members.join(", ") : "None chosen";

function StatusCell({ data }) {
  if (!data?.status) return null;
  return (
    <GatewayStatusChip tone={data.status.tone} label={data.status.label} />
  );
}

StatusCell.propTypes = {
  data: PropTypes.shape({
    status: PropTypes.shape({
      tone: PropTypes.string,
      label: PropTypes.string,
    }),
  }),
};

// Virtual servers: named MCP endpoints, /mcp/v/<slug>, each serving a chosen
// set of the org's servers and tools to chosen keys (org config
// mcp.virtual_servers, composed by the gateway). Rows open the editor.
export default function VirtualServersTab({ gatewayId }) {
  const { canEdit, disabledReason } = useGatewayAdmin();
  const { gateway, hosted, deploymentModeConfirmed } = useGatewayContext();
  // The address this browser calls the gateway at, not an internal default
  // (utils/gatewayEndpoint.js); the drawer builds its endpoint on it too.
  const baseUrl = reachableGatewayUrl(gateway?.baseUrl, {
    hosted,
    deploymentModeConfirmed,
  });
  const {
    data: config,
    isLoading,
    isError,
    refetch,
  } = useGatewayConfig(gatewayId);
  const {
    data: tools,
    isLoading: toolsLoading,
    isError: toolsError,
    isFetching: toolsFetching,
    refetch: refetchTools,
  } = useMCPTools(gatewayId);
  // Unknown inventory is not zero. Retained inventory is usable but stale
  // after a failed refresh, in both the table and the editor preview.
  const toolsKnown = Array.isArray(tools);
  const inventory = {
    known: toolsKnown,
    loading: toolsLoading,
    error: toolsError,
    fetching: toolsFetching,
    onRetry: () => refetchTools(),
  };
  const { data: mcpStatus, isError: statusError } = useMCPStatus(gatewayId);
  const { data: keys } = useApiKeys(gatewayId);
  // Below 640px the rows are stacked cards.
  const cards = useCardLayout();
  const [search, setSearch] = useState("");
  const [editing, setEditing] = useState(null); // { slug } or { slug: null }
  const workspacesEndpoint = endpoints?.workspaces?.list;
  const { data: workspaceGroups } = useQuery({
    queryKey: ["gateway-virtual-server-workspace-groups"],
    queryFn: async ({ signal }) => {
      if (!workspacesEndpoint) return [];
      try {
        const res = await axios.get(workspacesEndpoint, { signal });
        const list = res?.data?.result ?? res?.data?.results ?? res?.data ?? [];
        return Array.isArray(list) ? list : [];
      } catch {
        return [];
      }
    },
    enabled: Boolean(editing && workspacesEndpoint),
    staleTime: 60_000,
    retry: false,
    meta: { errorHandled: true },
  });
  const groupOptions = useMemo(
    () =>
      (Array.isArray(workspaceGroups) ? workspaceGroups : [])
        .filter((ws) => ws && ws.id)
        .map((ws) => ({ id: String(ws.id), name: ws.name || String(ws.id) })),
    [workspaceGroups],
  );

  const mcp = config?.mcp;
  // The same verdict as the page's chip and banner, so a row never reads
  // "MCP on" while the banner says no tool can be called.
  const verdictKind = mcpVerdict({
    status: mcpStatus,
    isError: statusError,
    mcpConfig: config ? mcp || {} : undefined,
  }).kind;
  const rows = useMemo(
    () =>
      virtualServerRows(mcp, tools, baseUrl).map((row) => ({
        ...row,
        candidateLabel:
          row.candidateCount == null
            ? toolsError
              ? "Unavailable"
              : "Not loaded"
            : `${row.candidateCount}${ruleDeniedNote(row.ruleDenied)}${toolsError ? " (stale)" : ""}`,
        status: virtualServerStatus({ kind: verdictKind }, row.candidateCount, {
          toolsKnown,
        }),
      })),
    [mcp, tools, baseUrl, verdictKind, toolsKnown, toolsError],
  );
  const shown = useMemo(() => {
    const term = search.trim().toLowerCase();
    if (!term) return rows;
    return rows.filter((row) =>
      [row.title, row.slug, row.id, row.description, ...row.members]
        .join(" ")
        .toLowerCase()
        .includes(term),
    );
  }, [rows, search]);
  const serverIds = useMemo(
    () => Object.keys(mcp?.servers || {}).sort(),
    [mcp],
  );
  const connectorIds = useMemo(() => connectorServerIds(mcp), [mcp]);
  const trustedServers = useMemo(() => trustedServerIds(mcp), [mcp]);

  const columnDefs = useMemo(
    () => [
      {
        headerName: "Name",
        colId: "title",
        field: "title",
        minWidth: 140,
        flex: 1.2,
        ...WRAP,
      },
      {
        headerName: "Slug",
        colId: "slug",
        field: "slug",
        minWidth: 110,
        flex: 0.9,
        ...WRAP,
      },
      {
        headerName: "Servers",
        colId: "members",
        valueGetter: ({ data }) => membersLabel(data.members),
        minWidth: 130,
        flex: 1.1,
        ...WRAP,
      },
      {
        headerName: "Tool candidates",
        colId: "tools",
        field: "candidateCount",
        valueFormatter: ({ data }) => data.candidateLabel,
        headerTooltip:
          "Uncomposed inventory, not the served tool count. The gateway resolves names and collisions.",
        // A note such as "(1 denied by an access rule)" wraps rather than
        // being cut, and hovering still shows the whole label.
        tooltipValueGetter: ({ data }) => data.candidateLabel,
        minWidth: 100,
        flex: 0.6,
        ...WRAP,
      },
      {
        headerName: "Who can use it",
        colId: "access",
        valueGetter: ({ data }) => accessSummary(data.access),
        // Hovering still shows the whole summary.
        tooltipValueGetter: ({ data }) => accessSummary(data.access),
        minWidth: 150,
        flex: 1.2,
        ...WRAP,
      },
      {
        headerName: "Endpoint",
        colId: "endpoint",
        field: "endpoint",
        valueFormatter: ({ value }) => value || "—",
        minWidth: 160,
        flex: 1.8,
        ...WRAP,
      },
      {
        headerName: "Status",
        colId: "status",
        valueGetter: ({ data }) => data.status?.label,
        cellRenderer: StatusCell,
        sortable: false,
        // Room for the widest label, "No candidates", beside its dot.
        minWidth: 160,
        flex: 0.8,
      },
      {
        headerName: "Not enforced",
        colId: "notEnforced",
        valueGetter: ({ data }) =>
          data.notEnforced.map((item) => item.label).join(", ") || "\u2014",
        tooltipValueGetter: ({ data }) =>
          data.notEnforced
            .map((item) => `${item.label}: ${item.detail}`)
            .join("\n"),
        minWidth: 140,
        flex: 1,
      },
    ],
    [],
  );

  const editingSlug = editing?.slug || null;
  const editingEntry = editingSlug ? mcp?.virtual_servers?.[editingSlug] : null;
  const openNew = () => {
    if (canEdit) setEditing({ slug: null });
  };
  const defaultEndpoint = mcpEndpoint(baseUrl, "");

  let body;
  if (isError) {
    body = (
      <GatewayEmptyState
        icon="monitoring"
        title="Virtual servers could not be loaded"
        description="The organization's gateway config did not load. Try again."
        actionLabel="Try again"
        onAction={() => refetch()}
      />
    );
  } else if (!isLoading && rows.length === 0) {
    body = (
      <GatewayEmptyState
        icon="mcp"
        title="No virtual servers yet"
        description="A virtual server is its own MCP endpoint with a chosen set of servers, tools and keys: give each agent only the tools it needs."
        actionLabel="New virtual server"
        onAction={openNew}
        actionDisabled={!canEdit}
      />
    );
  } else if (!isLoading && shown.length === 0) {
    body = (
      <GatewayEmptyState
        variant="no-results"
        title="No virtual servers match"
        actionLabel="Clear search"
        onAction={() => setSearch("")}
      />
    );
  } else if (cards && isLoading) {
    // Below 640 px the loading state previews the cards, never the wide grid.
    body = <StackedCardsSkeleton />;
  } else if (cards) {
    body = (
      <StackedRowCards
        aria-label="Virtual servers"
        rows={shown}
        getId={(row) => row.slug}
        onOpen={(row) => setEditing({ slug: row.slug })}
        renderTitle={(row) => row.title}
        renderStatus={(row) => (
          <GatewayStatusChip tone={row.status.tone} label={row.status.label} />
        )}
        // Three meta lines at most: the slug with its tool candidates, the
        // servers, and who can use it.
        renderMeta={(row) => [
          `${row.slug} · Tool candidates: ${row.candidateLabel}`,
          `Servers: ${membersLabel(row.members)}`,
          `Who can use it: ${accessSummary(row.access)}`,
        ]}
      />
    );
  } else {
    body = (
      <GatewayGrid
        rowData={isLoading ? undefined : shown}
        loading={isLoading}
        columnDefs={columnDefs}
        defaultColDef={DEFAULT_COL_DEF}
        stateKey="gateway-mcp-virtual-servers"
        getRowId={(params) => params.data.slug}
        onRowClicked={(event) => setEditing({ slug: event.data.slug })}
        rowStyle={{ cursor: "pointer" }}
        // Grows to its rows, so the footnote follows the last one with no
        // empty band between them.
        height="auto"
        domLayout="autoHeight"
      />
    );
  }

  const empty = !isLoading && !isError && rows.length === 0;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      {!canEdit && (
        <Typography color="text.secondary">{disabledReason}</Typography>
      )}
      {!empty && (
        <GatewayFilterBar
          search={search}
          onSearchChange={setSearch}
          searchPlaceholder="Search virtual servers"
          actions={
            <Button
              variant="contained"
              color="primary"
              startIcon={<McpIcon name="plus" size={16} />}
              onClick={openNew}
              disabled={!canEdit}
            >
              New virtual server
            </Button>
          }
        />
      )}

      <ToolInventoryNotice {...inventory} />
      {body}

      {defaultEndpoint && rows.length > 0 && (
        <Typography typography="s2" color="text.secondary">
          {`A client of ${defaultEndpoint} gets the virtual server bound to its key, else the organization default, else every server the organization's access default allows. Connector tools are not in that last set; they are reached only through a virtual server that includes the connector.`}
        </Typography>
      )}

      <VirtualServerDrawer
        open={Boolean(editing)}
        onClose={() => setEditing(null)}
        slug={editingSlug}
        entry={editingEntry}
        gatewayId={gatewayId}
        baseUrl={baseUrl}
        serverIds={serverIds}
        connectorIds={connectorIds}
        trustedServers={trustedServers}
        tools={tools || []}
        inventory={inventory}
        keys={keys || []}
        groups={groupOptions}
        takenSlugs={rows.map((row) => row.slug)}
      />
    </Box>
  );
}

VirtualServersTab.propTypes = {
  gatewayId: PropTypes.string,
};
