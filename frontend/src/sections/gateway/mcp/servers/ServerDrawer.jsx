import { useMCPReleaseFeatures } from "../hooks/useMCPReleaseFeatures";
import { NOT_AVAILABLE_IN_DEPLOYMENT } from "src/sections/omega/shell/agent-infrastructure-nav";
import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import ContentSkeleton from "src/components/content-skeleton";

import { paths } from "src/routes/paths";

import { GatewayDetailDrawer, GatewayStatusChip } from "../../components/frame";
import ConfirmDialog from "../../components/ConfirmDialog";
import EventTime from "../../components/EventTime";
import { formatLatency } from "../../utils/formatters";
import {
  useMCPPrompts,
  useMCPResources,
  useRemoveMCPServer,
} from "../hooks/useMCPConfig";
import { useMCPToolCalls } from "../hooks/useMCPToolCalls";
import { useMCPToolCallFeatures } from "../hooks/useMCPToolCallFeatures";
import KeyValueList from "../components/KeyValueList";
import SectionTitle from "../components/SectionTitle";
import ServerMark from "../components/ServerMark";
import { OWN_CALLS_ONLY, callOutcomeOf, toolLabel } from "../calls/toolCalls";
import { apiErrorMessage } from "../api";
import { plural } from "../utils";
import { GATEWAY_MONO } from "../../utils/fonts";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { isGatewayControlHidden } from "../../shell/page-status";
import { DEFAULT_CALL_SECONDS, storedCallSeconds } from "./catalog";
import { removeServerMessage } from "./removeServer";
import ServedToolsPanel from "./ServedToolsPanel";
import RuntimeNotice from "../runtimeNotice";
import { PageLink } from "../../components/frame";

function Section({ title, note, actions, children }) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <SectionTitle
        title={title}
        note={note}
        actions={actions}
        component="h3"
      />
      {children}
    </Box>
  );
}

Section.propTypes = {
  title: PropTypes.string.isRequired,
  note: PropTypes.node,
  actions: PropTypes.node,
  children: PropTypes.node,
};

function Rows({ children }) {
  return (
    <Box
      sx={{
        "& > *": { borderTop: "1px solid", borderColor: "divider" },
      }}
    >
      {children}
    </Box>
  );
}

Rows.propTypes = { children: PropTypes.node };

function Row({ primary, secondary, end }) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1,
        px: 1.25,
        py: 0.75,
        minWidth: 0,
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography typography="s1" sx={{ overflowWrap: "anywhere" }}>
          {primary}
        </Typography>
        {secondary && (
          <Typography
            typography="s2"
            color="text.secondary"
            sx={{ overflowWrap: "anywhere" }}
          >
            {secondary}
          </Typography>
        )}
      </Box>
      {end}
    </Box>
  );
}

Row.propTypes = {
  primary: PropTypes.node,
  secondary: PropTypes.node,
  end: PropTypes.node,
};

// The tools the server itself lists, from the same inventory as the server
// card's count, before virtual-server and key policy. Served tools, below,
// is what clients of an endpoint get.
function ServerTools({ tools, loading, error, onRetry }) {
  const count = loading || error ? "" : ` (${tools.length})`;
  return (
    <Box
      component="section"
      aria-label="Tools on this server"
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <SectionTitle
        title={`Tools on this server${count}`}
        note="The tools this server lists. Served tools, below, shows what clients get."
        component="h3"
      />
      {loading ? (
        <ContentSkeleton
          variant="rows"
          rows={3}
          label="Loading this server's tools"
        />
      ) : error ? (
        <Alert
          severity="error"
          action={
            onRetry ? (
              <Button variant="outlined" size="small" onClick={onRetry}>
                Try again
              </Button>
            ) : undefined
          }
        >
          This server&apos;s tools could not be loaded.
        </Alert>
      ) : tools.length === 0 ? (
        <Typography typography="s2" color="text.secondary">
          This server lists no tools yet.
        </Typography>
      ) : (
        <Rows>
          {tools.map((tool) => (
            <Row
              key={tool.name}
              primary={tool.upstream_name || tool.name}
              secondary={tool.description}
              end={
                tool.quarantined ? (
                  <GatewayStatusChip tone="warning" label="Quarantined" />
                ) : undefined
              }
            />
          ))}
        </Rows>
      )}
    </Box>
  );
}

ServerTools.propTypes = {
  tools: PropTypes.array.isRequired,
  loading: PropTypes.bool,
  error: PropTypes.bool,
  onRetry: PropTypes.func,
};

// How the server signs in, in words: the credential's kind, then what needs
// attention and the header it is sent in. A credential that is set needs no
// state word ("Stored credential", not "Stored credential (stored)").
function authText(auth) {
  if (auth.kind === "none") return "None";
  const states = {
    not_set: "not set",
    revoked: "revoked",
    expired: "expired",
    needs_reauth: "needs re-entry",
  };
  const parts = [auth.label];
  if (auth.state !== "set" && states[auth.state]) {
    parts.push(states[auth.state]);
  }
  if (auth.header) parts.push(`sent in ${auth.header}`);
  return parts.join(", ");
}

// One server: where it is, how the gateway reaches it, what it serves and
// what was called on it lately. Edit, remove, try a tool.
export default function ServerDrawer({
  row,
  gatewayId,
  onClose,
  onEdit,
  canEdit = true,
  runtimeOff = false,
  tools,
  toolsLoading = false,
  toolsError = false,
  onRetryTools,
  usedBy = [],
}) {
  const { canEdit: readsAllCalls } = useGatewayAdmin();
  const navigate = useNavigate();
  const { explorer } = useMCPToolCallFeatures(gatewayId);
  const features = useMCPReleaseFeatures(gatewayId);
  // Shown unless the vault switch is off, which disables it with the line.
  const credentialVault =
    features.shown?.credentialVault ?? features.credentialVault;
  const credentialVaultOff = features.off?.credentialVault === true;
  const [confirmRemove, setConfirmRemove] = useState(false);
  const removeMutation = useRemoveMCPServer();
  const { data: resources } = useMCPResources(gatewayId, {
    enabled: !runtimeOff,
  });
  const { data: prompts } = useMCPPrompts(gatewayId, { enabled: !runtimeOff });
  const serverId = row?.id;
  const {
    data: callPages,
    isLoading: callsLoading,
    isError: callsError,
    refetch: refetchCalls,
  } = useMCPToolCalls(
    { server_id: serverId, limit: 10 },
    { gatewayId, enabled: explorer && Boolean(serverId) && !runtimeOff },
  );

  const own = (list) =>
    (list || []).filter((item) => item.server_id === serverId);
  const serverResources = own(resources);
  const serverTools = own(tools);
  const serverPrompts = own(prompts);
  const calls = callPages?.pages?.[0]?.results || [];
  const mcpUrl = paths.dashboard.gateway.mcp;

  const remove = () => {
    if (!canEdit || !serverId || removeMutation.isPending) return;
    removeMutation.mutate(
      { gatewayId, serverId },
      {
        onSuccess: () => {
          enqueueSnackbar(`Server "${serverId}" removed`, {
            variant: "success",
          });
          setConfirmRemove(false);
          onClose();
        },
        onError: (error) => {
          // The reason can be another server, which the message names.
          enqueueSnackbar(apiErrorMessage(error, "Failed to remove server"), {
            variant: "error",
          });
          setConfirmRemove(false);
        },
      },
    );
  };

  return (
    <GatewayDetailDrawer
      open={Boolean(row)}
      onClose={onClose}
      title={serverId || ""}
      subtitle="MCP server"
      width={640}
    >
      {row && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1.25,
              flexWrap: "wrap",
            }}
          >
            <ServerMark id={row.id} url={row.url} size={40} />
            <GatewayStatusChip
              tone={row.health.tone}
              label={row.health.label}
            />
            <Box
              sx={{
                display: "flex",
                gap: 1,
                ml: { sm: "auto" },
                flexWrap: "wrap",
              }}
            >
              <GatewayAdminOnly allowed={canEdit}>
                <Button
                  variant="outlined"
                  onClick={() => onEdit(row)}
                  disabled={!canEdit}
                >
                  Edit
                </Button>
              </GatewayAdminOnly>
              <GatewayAdminOnly allowed={canEdit}>
                <Button
                  variant="outlined"
                  onClick={() => setConfirmRemove(true)}
                  disabled={!canEdit}
                >
                  Remove
                </Button>
              </GatewayAdminOnly>
            </Box>
          </Box>

          {row.lastError && (
            <Typography
              typography="s2"
              color="error.main"
              sx={{ fontFamily: GATEWAY_MONO, overflowWrap: "anywhere" }}
            >
              {`Last error: ${row.lastError}`}
            </Typography>
          )}

          <KeyValueList
            rows={[
              { label: "URL", value: row.url || "—", mono: true },
              { label: "Transport", value: row.transport },
              { label: "Authentication", value: authText(row.auth) },
              {
                label: "Time limit for one call",
                value: `${storedCallSeconds(row.config) ?? DEFAULT_CALL_SECONDS} seconds`,
              },
              {
                label: "Tool list refreshed",
                value: row.lastRefreshed ? (
                  <EventTime value={row.lastRefreshed} />
                ) : undefined,
              },
            ]}
          />

          {!runtimeOff && (
            <ServerTools
              tools={serverTools}
              loading={toolsLoading}
              error={toolsError}
              onRetry={onRetryTools}
            />
          )}

          {runtimeOff ? (
            <RuntimeNotice />
          ) : isGatewayControlHidden("mcpServedTools") ? null : canEdit ? (
            <ServedToolsPanel
              key={serverId}
              gatewayId={gatewayId}
              serverId={serverId}
            />
          ) : (
            <Typography typography="s2" color="text.secondary">
              Live served-tool inventory is available to organization Owners and
              Admins.
            </Typography>
          )}

          {!runtimeOff &&
            (serverResources.length > 0 || serverPrompts.length > 0) && (
              <Section
                title="Resources and prompts"
                note={`${plural(serverResources.length, "resource")}, ${plural(serverPrompts.length, "prompt")}`}
              >
                <Rows>
                  {serverResources.map((resource) => (
                    <Row
                      key={resource.uri}
                      primary={resource.name || resource.uri}
                      secondary={resource.uri}
                      end={
                        <Typography typography="s2" color="text.secondary">
                          Resource
                        </Typography>
                      }
                    />
                  ))}
                  {serverPrompts.map((prompt) => (
                    <Row
                      key={prompt.name}
                      primary={prompt.name}
                      secondary={prompt.description}
                      end={
                        <Typography typography="s2" color="text.secondary">
                          Prompt
                        </Typography>
                      }
                    />
                  ))}
                </Rows>
              </Section>
            )}

          {!runtimeOff && explorer && (
            <Section
              title="Recent tool calls"
              actions={
                <PageLink
                  onClick={() =>
                    navigate(
                      `${mcpUrl}?tab=calls&server=${encodeURIComponent(row.id)}`,
                    )
                  }
                >
                  View all
                </PageLink>
              }
            >
              {callsLoading ? (
                <Skeleton variant="rounded" height={80} />
              ) : callsError ? (
                <Alert
                  severity="error"
                  action={
                    <Button
                      variant="outlined"
                      size="small"
                      onClick={() => refetchCalls()}
                    >
                      Try again
                    </Button>
                  }
                >
                  Recent tool calls could not be loaded.
                </Alert>
              ) : calls.length === 0 ? (
                <Typography typography="s2" color="text.secondary">
                  {readsAllCalls
                    ? "No tool calls recorded for this server."
                    : `No tool call on this server is recorded for you. ${OWN_CALLS_ONLY}`}
                </Typography>
              ) : (
                <Rows>
                  {calls.map((call) => {
                    const outcome = callOutcomeOf(call);
                    return (
                      <Row
                        key={call.id}
                        primary={toolLabel(call)}
                        secondary={
                          <>
                            <EventTime value={call.started_at} />
                            {` · ${formatLatency(call.latency_ms)}`}
                          </>
                        }
                        end={
                          <GatewayStatusChip
                            tone={outcome.tone}
                            label={outcome.label}
                          />
                        }
                      />
                    );
                  })}
                </Rows>
              )}
            </Section>
          )}

          {!runtimeOff && (credentialVault || credentialVaultOff) && (
            <Box>
              <PageLink
                disabled={credentialVaultOff}
                aria-describedby={
                  credentialVaultOff ? "mcp-manage-credentials-off" : undefined
                }
                onClick={() => navigate(`${mcpUrl}?tab=credentials`)}
                sx={{
                  "&:disabled": { color: "text.disabled", cursor: "default" },
                }}
              >
                Manage credentials
              </PageLink>
              {credentialVaultOff && (
                <Typography
                  id="mcp-manage-credentials-off"
                  typography="s2"
                  color="text.secondary"
                >
                  {NOT_AVAILABLE_IN_DEPLOYMENT}
                </Typography>
              )}
            </Box>
          )}
        </Box>
      )}

      <ConfirmDialog
        open={confirmRemove}
        onClose={() => setConfirmRemove(false)}
        onConfirm={remove}
        title="Remove server?"
        showClose
        message={removeServerMessage(serverId, usedBy)}
        confirmLabel="Remove server"
        confirmColor="error"
        isLoading={removeMutation.isPending}
      />
    </GatewayDetailDrawer>
  );
}

ServerDrawer.propTypes = {
  usedBy: PropTypes.arrayOf(PropTypes.string),
  runtimeOff: PropTypes.bool,
  // The organization's tool inventory (useMCPTools), with its load state.
  tools: PropTypes.array,
  toolsLoading: PropTypes.bool,
  toolsError: PropTypes.bool,
  onRetryTools: PropTypes.func,
  // Owner or Admin (useGatewayAdmin): only they may edit or remove a server.
  canEdit: PropTypes.bool,
  row: PropTypes.object,
  gatewayId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onEdit: PropTypes.func.isRequired,
};
