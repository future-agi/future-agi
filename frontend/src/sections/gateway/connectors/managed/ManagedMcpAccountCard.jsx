import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Divider from "@mui/material/Divider";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";

import { GatewayStatusChip } from "../../components/frame";
import { GATEWAY_MONO } from "../../utils/fonts";
import { CONNECTION_SCOPES } from "../connection-scope";
import { ConnectionScopeBadge } from "../components/ConnectionScopePicker";
import SignInAccounts from "../components/SignInAccounts";
import { connectionStatusMeta, postureMeta } from "./managedMcpHelpers";

const VISIBLE_SCOPES_LIMIT = 6;

function formatConnectedAt(value) {
  if (!value) return null;
  const ms = Date.parse(value);
  if (Number.isNaN(ms)) return null;
  try {
    return new Intl.DateTimeFormat(undefined, {
      dateStyle: "medium",
      timeStyle: "short",
    }).format(new Date(ms));
  } catch {
    return null;
  }
}

export default function ManagedMcpAccountCard({
  app,
  catalogApp,
  catalogServer,
  posture,
  connection,
  requestedScopes = [],
  gatewaySynced = true,
  canManage = false,
  reconnecting = false,
  disconnecting = false,
  actionError = null,
  onReconnect,
  onDisconnect,
  ownRead,
  readiness,
}) {
  const [showAllScopes, setShowAllScopes] = useState(false);

  const status = connectionStatusMeta(connection?.state, gatewaySynced);
  const postureInfo = postureMeta(posture);
  const scopeValue =
    connection?.scope === "personal"
      ? CONNECTION_SCOPES.PERSONAL
      : CONNECTION_SCOPES.WORKSPACE;
  const connectedDate = useMemo(
    () => formatConnectedAt(connection?.connected_at),
    [connection?.connected_at],
  );
  const displayedScopes = showAllScopes
    ? requestedScopes
    : requestedScopes.slice(0, VISIBLE_SCOPES_LIMIT);
  const hasMoreScopes = requestedScopes.length > VISIBLE_SCOPES_LIMIT;

  return (
    <Box
      component="section"
      aria-label="Connection and account"
      data-testid="managed-mcp-account-card"
      sx={{
        p: 2,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
        }}
      >
        <Typography
          component="h2"
          typography="s1"
          fontWeight="fontWeightSemiBold"
          color="text.primary"
        >
          Account &amp; permissions
        </Typography>
        <Box data-testid="managed-account-status-chip">
          <GatewayStatusChip tone={status.tone} label={status.label} />
        </Box>
      </Box>

      {/* Scope & account metadata */}
      <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
        <Box sx={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: 0.75 }}>
          <ConnectionScopeBadge
            scope={scopeValue}
            ownerLabel={connection?.account_label || undefined}
          />
        </Box>
        {connection?.account_label && (
          <Typography
            typography="s2"
            color="text.primary"
            data-testid="managed-account-label"
            sx={{ overflowWrap: "anywhere" }}
          >
            {connection.account_label}
          </Typography>
        )}
        <Typography typography="s3" color="text.secondary">
          {postureInfo.detail}
        </Typography>
        {connectedDate && (
          <Typography typography="s3" color="text.secondary">
            {`Connected ${connectedDate}`}
          </Typography>
        )}
      </Box>

      {/* Requested OAuth scopes / permissions */}
      {requestedScopes.length > 0 && (
        <>
          <Divider />
          <Box
            data-testid="managed-requested-scopes"
            sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}
          >
            <Typography
              component="h3"
              typography="s2"
              fontWeight="fontWeightMedium"
              color="text.primary"
            >
              {`Requested scopes (${requestedScopes.length})`}
            </Typography>
            <Box
              component="ul"
              sx={{
                listStyle: "none",
                m: 0,
                p: 0,
                display: "flex",
                flexWrap: "wrap",
                gap: 0.625,
              }}
            >
              {displayedScopes.map((scopeItem) => (
                <Box
                  component="li"
                  key={scopeItem}
                  sx={{
                    px: 0.85,
                    py: 0.25,
                    borderRadius: 0.75,
                    border: "1px solid",
                    borderColor: "divider",
                    bgcolor: "background.default",
                    fontFamily: GATEWAY_MONO,
                    typography: "s3",
                    color: "text.secondary",
                    maxWidth: "100%",
                    overflowWrap: "anywhere",
                  }}
                >
                  {scopeItem}
                </Box>
              ))}
            </Box>
            {hasMoreScopes && (
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={() => setShowAllScopes((prev) => !prev)}
                sx={{ alignSelf: "flex-start" }}
              >
                {showAllScopes
                  ? "Show fewer scopes"
                  : `Show all ${requestedScopes.length} scopes`}
              </Button>
            )}
          </Box>
        </>
      )}

      {/* Existing account rows (when catalog server carries individual accounts) */}
      {catalogApp &&
        catalogServer &&
        Array.isArray(catalogServer.accounts) &&
        catalogServer.accounts.length > 0 && (
          <>
            <Divider />
            <SignInAccounts
              app={catalogApp}
              server={catalogServer}
              canManage={canManage}
              readiness={readiness}
              ownRead={ownRead}
            />
          </>
        )}

      {actionError && (
        <Alert severity="error" role="alert" data-testid="managed-account-error">
          {actionError}
        </Alert>
      )}

      {/* Reconnect & Disconnect actions */}
      {(connection?.can_reconnect || (connection?.can_disconnect && canManage)) && (
        <>
          <Divider />
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              flexWrap: "wrap",
              gap: 1,
            }}
          >
            {connection?.can_reconnect && typeof onReconnect === "function" && (
              <Button
                size="small"
                variant="outlined"
                color="primary"
                disabled={reconnecting || disconnecting}
                data-testid="managed-account-reconnect-btn"
                startIcon={
                  reconnecting ? (
                    <CircularProgress size={13} color="inherit" />
                  ) : (
                    <Iconify icon="solar:refresh-linear" width={14} />
                  )
                }
                onClick={onReconnect}
              >
                {reconnecting
                  ? "Reconnecting…"
                  : connection?.state === "needs_sign_in"
                    ? `Sign in to ${app.name}`
                    : "Reconnect"}
              </Button>
            )}
            {connection?.can_disconnect &&
              canManage &&
              typeof onDisconnect === "function" && (
                <Button
                  size="small"
                  variant="outlined"
                  color="error"
                  disabled={disconnecting || reconnecting}
                  data-testid="managed-account-disconnect-btn"
                  startIcon={
                    disconnecting ? (
                      <CircularProgress size={13} color="inherit" />
                    ) : (
                      <Iconify
                        icon="solar:trash-bin-minimalistic-linear"
                        width={14}
                      />
                    )
                  }
                  onClick={onDisconnect}
                >
                  {disconnecting ? "Disconnecting…" : "Disconnect"}
                </Button>
              )}
          </Box>
        </>
      )}
    </Box>
  );
}

ManagedMcpAccountCard.propTypes = {
  app: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
  }).isRequired,
  catalogApp: PropTypes.object,
  catalogServer: PropTypes.object,
  posture: PropTypes.string,
  connection: PropTypes.shape({
    state: PropTypes.string,
    scope: PropTypes.string,
    account_label: PropTypes.string,
    connected_at: PropTypes.string,
    can_reconnect: PropTypes.bool,
    can_disconnect: PropTypes.bool,
  }),
  requestedScopes: PropTypes.arrayOf(PropTypes.string),
  gatewaySynced: PropTypes.bool,
  canManage: PropTypes.bool,
  reconnecting: PropTypes.bool,
  disconnecting: PropTypes.bool,
  actionError: PropTypes.string,
  onReconnect: PropTypes.func,
  onDisconnect: PropTypes.func,
  ownRead: PropTypes.object,
  readiness: PropTypes.object,
};
