import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayStatusChip,
} from "../../components/frame";
import ConfirmDialog from "../../components/ConfirmDialog";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { useMCPStatus } from "../hooks/useMCPConfig";
import {
  isHostedClosed,
  isGatewayRuntimeSurfaceOff,
  useOptionalGatewayContext,
} from "../hooks/hostedAvailability";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import EventTime from "../../components/EventTime";
import { EVENT_TIME_CELL_STYLE, formatEventTime } from "../../utils/eventTime";
import { apiErrorMessage } from "../api";
import {
  useMCPCredentials,
  useRevokeMCPCredential,
} from "../hooks/useMCPCredentials";
import {
  useMCPReleaseFeatures,
  useMCPWriteHold,
} from "../hooks/useMCPReleaseFeatures";
import FilterSelect from "../components/FilterSelect";
import McpIcon from "../components/McpIcon";
import NotAvailableState from "../components/NotAvailableState";
import StackedCardsSkeleton from "../../components/StackedCardsSkeleton";
import useCardLayout from "../../components/useCardLayout";
import CredentialCards from "./CredentialCards";
import {
  AddCredentialDialog,
  RotateCredentialDialog,
} from "./CredentialDialogs";
import {
  STATUS_OPTIONS,
  headerLabel,
  kindLabel,
  serversWithActiveCredential,
  statusOf,
} from "./credentials";

const ROW_HEIGHT = 40;

// A date cell: 8 px side padding and 135 px hold this year's "Nov 20,
// 10:00 AM" on one line inside the 1050 px the grid has at 1440; an older
// date with its year wraps rather than hiding behind the pinned actions.
const DATE_MIN_WIDTH = 135;
const DATE_CELL_STYLE = {
  ...EVENT_TIME_CELL_STYLE,
  paddingLeft: 8,
  paddingRight: 8,
};

function StatusCell({ value }) {
  const status = statusOf(value);
  return <GatewayStatusChip tone={status.tone} label={status.label} />;
}

StatusCell.propTypes = { value: PropTypes.string };

function TimeCell({ value }) {
  return <EventTime value={value} />;
}

TimeCell.propTypes = { value: PropTypes.string };

// The vault records the use of a sign-in account only, so an empty date of a
// token or an API key does not mean that nobody uses it.
function LastUsedCell({ value, data }) {
  const fallback = data?.kind === "oauth" ? undefined : "Not recorded";
  return <EventTime value={value} fallback={fallback} />;
}

LastUsedCell.propTypes = { value: PropTypes.string, data: PropTypes.object };

function ActionsCell({ data, context }) {
  if (data.kind === "oauth") {
    const personal = data.scope === "user";
    const blocked = !personal && !context.canEdit;
    // The pinned column is narrow: the link reads "Manage", its name says
    // whose account.
    return (
      <Link
        color="text.link"
        underline="always"
        typography="s1"
        aria-label={personal ? "Manage your account" : "Manage shared account"}
        href={
          personal
            ? `${paths.dashboard.gateway.integrations}?connect=${encodeURIComponent(data.server_id)}`
            : paths.dashboard.gateway.integrations
        }
        aria-disabled={blocked || undefined}
        onClick={(event) => event.stopPropagation()}
        sx={
          blocked
            ? { pointerEvents: "none", color: "text.disabled" }
            : undefined
        }
      >
        Manage
      </Link>
    );
  }
  if (data.status !== "active") return null;
  return (
    <Box sx={{ display: "flex", gap: 1, height: "100%", alignItems: "center" }}>
      {["bearer", "api_key"].includes(data.kind) && (
        <Button
          size="small"
          variant="outlined"
          disabled={!context.canEdit || context.writeHeld}
          onClick={(event) => {
            event.stopPropagation();
            context.onRotate(data);
          }}
        >
          Rotate
        </Button>
      )}
      <Button
        size="small"
        variant="outlined"
        disabled={!context.canEdit || context.writeHeld}
        onClick={(event) => {
          event.stopPropagation();
          context.onRevoke(data);
        }}
      >
        Revoke
      </Button>
    </Box>
  );
}

ActionsCell.propTypes = { data: PropTypes.object, context: PropTypes.object };

// The org's MCP credential vault: the tokens and API keys the gateway sends
// to upstream MCP servers. Values are write-only; only an org owner or admin
// may add, rotate or revoke one.
export default function CredentialsTab({ gatewayId }) {
  // A deployment with the vault switched off keeps the tab and opens this
  // instead: no list is read and no write is offered.
  const features = useMCPReleaseFeatures(gatewayId);
  if (features.off?.credentialVault === true)
    return (
      <NotAvailableState reason="The credential vault is switched off for this deployment, so credentials cannot be stored or changed here." />
    );
  return (
    <EnabledCredentialsTab
      gatewayId={gatewayId}
      catalogEnabled={features.catalog}
    />
  );
}

function EnabledCredentialsTab({ gatewayId, catalogEnabled }) {
  const { canEdit } = useGatewayAdmin();
  const gwCtx = useOptionalGatewayContext();
  const statusRead = useMCPStatus(gatewayId);
  const hostedClosed = isHostedClosed({
    status: statusRead.data,
    isError: statusRead.isError,
    isLoading: statusRead.isLoading,
    gatewayHosted: gwCtx?.hosted,
    deploymentModeConfirmed: gwCtx?.deploymentModeConfirmed,
  });
  const connectorsAvailable =
    catalogEnabled !== false &&
    !hostedClosed &&
    !isGatewayRuntimeSurfaceOff(statusRead.data);
  const navigate = useNavigate();
  const { data: config, isLoading: configLoading } =
    useGatewayConfig(gatewayId);
  const {
    data,
    isLoading: vaultLoading,
    isError,
    refetch,
  } = useMCPCredentials();
  // The empty state and the Add button depend on the org's servers too.
  const isLoading = vaultLoading || configLoading;
  const revoke = useRevokeMCPCredential();
  const hold = useMCPWriteHold();
  // Below 640px the rows are stacked cards.
  const cards = useCardLayout();
  const [search, setSearch] = useState("");
  const [serverId, setServerId] = useState("");
  const [status, setStatus] = useState("");
  const [adding, setAdding] = useState(false);
  const [rotating, setRotating] = useState(null);
  const [revoking, setRevoking] = useState(null);

  const rows = useMemo(() => data?.rows || [], [data]);
  const serverIds = useMemo(
    () => Object.keys(config?.mcp?.servers || {}).sort(),
    [config],
  );
  const taken = useMemo(() => serversWithActiveCredential(rows), [rows]);

  const shown = useMemo(() => {
    const term = search.trim().toLowerCase();
    return rows.filter(
      (row) =>
        (!serverId || row.server_id === serverId) &&
        (!status || row.status === status) &&
        (!term ||
          [row.server_id, row.label, row.header_name, row.kind]
            .join(" ")
            .toLowerCase()
            .includes(term)),
    );
  }, [rows, search, serverId, status]);

  const columnDefs = useMemo(
    () => [
      {
        headerName: "Server",
        colId: "server",
        field: "server_id",
        minWidth: 110,
      },
      {
        headerName: "Kind",
        colId: "kind",
        field: "kind",
        valueFormatter: ({ value }) => kindLabel(value),
        minWidth: 90,
        flex: 0.8,
      },
      {
        headerName: "Sent in",
        colId: "header",
        valueGetter: ({ data: row }) => headerLabel(row),
        minWidth: 120,
      },
      {
        headerName: "Label",
        colId: "label",
        field: "label",
        valueFormatter: ({ value }) => value || "—",
        minWidth: 90,
      },
      {
        headerName: "Status",
        colId: "status",
        field: "status",
        cellRenderer: StatusCell,
        minWidth: 95,
        flex: 0.8,
      },
      {
        headerName: "Created",
        colId: "created",
        field: "created_at",
        cellRenderer: TimeCell,
        cellStyle: DATE_CELL_STYLE,
        minWidth: DATE_MIN_WIDTH,
      },
      {
        headerName: "Rotated",
        colId: "rotated",
        field: "rotated_at",
        cellRenderer: TimeCell,
        cellStyle: DATE_CELL_STYLE,
        minWidth: DATE_MIN_WIDTH,
      },
      {
        headerName: "Last used",
        colId: "used",
        field: "last_used_at",
        cellRenderer: LastUsedCell,
        cellStyle: DATE_CELL_STYLE,
        minWidth: DATE_MIN_WIDTH,
      },
      {
        headerName: "",
        colId: "actions",
        cellRenderer: ActionsCell,
        sortable: false,
        resizable: false,
        // A fixed width, no flex: a pinned column that flexes takes a share
        // of the whole grid and clips the dates behind it. 140 px holds
        // Rotate and Revoke inside 8 px cell padding.
        width: 140,
        minWidth: 140,
        maxWidth: 140,
        flex: 0,
        cellStyle: { paddingLeft: 8, paddingRight: 8 },
        pinned: "right",
      },
    ],
    [],
  );

  const context = useMemo(
    () => ({
      canEdit,
      writeHeld: hold.held,
      connectorsAvailable,
      onRotate: setRotating,
      onRevoke: setRevoking,
    }),
    [canEdit, connectorsAvailable, hold.held],
  );

  const confirmRevoke = async () => {
    if (!canEdit || !revoking || revoke.isPending || hold.held) return;
    const target = revoking;
    try {
      const result = await revoke.mutateAsync(target.id);
      if (result?.gateway_synced === false) {
        enqueueSnackbar(
          "Revocation saved in the vault, but gateway removal is unconfirmed. The gateway may still send this credential until a successful sync. Use Reload config to try the sync again; do not revoke it again.",
          { variant: "warning" },
        );
      } else {
        enqueueSnackbar(`Credential for ${target.server_id} revoked`, {
          variant: "success",
        });
      }
    } catch (err) {
      enqueueSnackbar(
        apiErrorMessage(err, "The credential could not be revoked."),
        {
          variant: "error",
        },
      );
    }
    setRevoking(null);
  };

  const filtered = Boolean(search || serverId || status);
  const canAdd = canEdit && serverIds.length > 0;
  const openAdd = () => {
    if (canAdd) setAdding(true);
  };

  let body;
  if (isError) {
    body = (
      <GatewayEmptyState
        variant="error"
        icon="monitoring"
        title="Credentials could not be loaded"
        description="The credential vault did not answer. Try again."
        actionLabel="Try again"
        onAction={() => refetch()}
      />
    );
  } else if (!isLoading && rows.length === 0) {
    body = (
      <GatewayEmptyState
        icon="keys"
        title="No stored credentials"
        description={
          serverIds.length > 0
            ? "Tokens and API keys for servers that need one are kept here, encrypted, never in the config, and never shown again. None of this organization's servers has one yet."
            : "Add an MCP server first. Tokens and API keys it needs are kept here, encrypted, and never shown again."
        }
        // With no server yet, the one action goes to where a server is added.
        actionLabel={
          canAdd
            ? "Add credential"
            : !hostedClosed && canEdit && serverIds.length === 0
              ? "Add server"
              : undefined
        }
        onAction={
          canAdd
            ? openAdd
            : () => navigate(`${paths.dashboard.gateway.mcp}?tab=servers&add=1`)
        }
      />
    );
  } else if (!isLoading && shown.length === 0 && filtered) {
    body = (
      <GatewayEmptyState
        variant="no-results"
        title="No credentials match"
        actionLabel="Clear filters"
        onAction={() => {
          setSearch("");
          setServerId("");
          setStatus("");
        }}
      />
    );
  } else {
    body =
      cards && isLoading ? (
        <StackedCardsSkeleton />
      ) : cards && shown.length > 0 ? (
        <CredentialCards
          rows={shown}
          context={context}
          formatDate={formatEventTime}
        />
      ) : (
        <GatewayGrid
          rowData={isLoading ? undefined : shown}
          loading={isLoading}
          columnDefs={columnDefs}
          context={context}
          stateKey="gateway-mcp-credentials-v2"
          getRowId={(params) => params.data.id}
          height={Math.min(
            Math.max(ROW_HEIGHT * Math.max(shown.length, 3) + 42, 200),
            560,
          )}
        />
      );
  }

  const empty = !isLoading && !isError && rows.length === 0;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      {!empty && (
        <GatewayFilterBar
          search={search}
          onSearchChange={setSearch}
          searchPlaceholder="Search server or label"
          actions={
            <Button
              variant="contained"
              color="primary"
              startIcon={<McpIcon name="plus" size={16} />}
              onClick={openAdd}
              disabled={!canAdd}
            >
              Add credential
            </Button>
          }
        >
          <FilterSelect
            label="Server"
            value={serverId}
            onChange={setServerId}
            options={serverIds.map((id) => ({ value: id, label: id }))}
            allLabel="All servers"
          />
          <FilterSelect
            label="Status"
            value={status}
            onChange={setStatus}
            options={STATUS_OPTIONS}
            allLabel="All statuses"
          />
        </GatewayFilterBar>
      )}

      {body}

      {data?.count > rows.length && (
        <Typography typography="s2" color="text.secondary">
          {`Showing the first ${rows.length} of ${data.count} credentials.`}
        </Typography>
      )}

      <AddCredentialDialog
        open={adding}
        onClose={() => setAdding(false)}
        serverIds={serverIds}
        taken={taken}
      />
      <RotateCredentialDialog
        credential={rotating}
        onClose={() => setRotating(null)}
      />
      <ConfirmDialog
        open={canEdit && Boolean(revoking)}
        onClose={() => setRevoking(null)}
        onConfirm={confirmRevoke}
        title="Revoke credential?"
        message={
          revoking
            ? `This revokes the credential in the vault and the gateway stops sending it to ${revoking.server_id} after a successful sync; this does not invalidate the token at its vendor.`
            : ""
        }
        showClose
        confirmLabel="Revoke credential"
        confirmColor="error"
        isLoading={revoke.isPending}
      />
    </Box>
  );
}

EnabledCredentialsTab.propTypes = {
  gatewayId: PropTypes.string,
  catalogEnabled: PropTypes.bool,
};

CredentialsTab.propTypes = {
  gatewayId: PropTypes.string,
};
