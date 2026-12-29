import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import NotInReleaseChip from "src/components/NotInRelease/NotInReleaseChip";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import ConfirmDialog from "src/sections/gateway/components/ConfirmDialog";

import { GatewayStatusChip } from "../../components/frame";
import {
  currentOwnRemoval,
  gatewayCleanupWarning,
  ownCleanupState,
  ownDisconnectTarget,
  OWN_DISCONNECT_SCOPE,
  OWN_DISCONNECT_UNKNOWN,
  RETRY_DISCONNECT,
  UNFINISHED_LABEL,
  vendorCleanupWarning,
} from "./connection-cleanup";
import { LEAVE_WARNING, serverStartTarget } from "../connect-flow";
import { CONNECTORS_OFF } from "../mcp-turn-on";
import { useDisconnectAccount } from "../hooks/useConnectorCatalog";
import {
  useAccountsHeldByDrawer,
  useStartConnect,
} from "../hooks/useMyConnections";
import { signInActionLabel, useAccountLeftList } from "../signin-result";
import { READINESS_LABELS, READINESS_STATUS } from "../catalog-model";
import { accountReadiness } from "../readiness-cutover";

// The reader's own account on the server, on the gateway status chip.
const STATUS = {
  needs_reauth: { tone: "warning", label: "Needs a new sign-in" },
  expired: { tone: "warning", label: "Expired" },
  revoked: { tone: "neutral", label: "Disconnected" },
};
const NOT_CONNECTED = { tone: "neutral", label: "Not connected" };

// Stored readiness is not a vendor-discovery result.
const NOT_STARTABLE = {
  microsoft_coming_soon: NOT_IN_RELEASE,
  org_oauth_app_required:
    "This app signs in only through your organization's own OAuth app registration with its vendor, such as Google or Microsoft. An Owner or Admin must register it under Connectors first.",
  oauth_client_unreadable:
    "Your organization's OAuth app for this server cannot be read. An Owner or Admin must replace it first.",
  client_not_confirmed:
    "Future AGI cannot confirm from here that this server accepts a sign-in without your own OAuth app. An Owner or Admin can add one.",
  // The page banner's own words for the switch (mcp-turn-on.js).
  mcp_off: CONNECTORS_OFF,
  per_user_channel_off:
    "This deployment does not connect each person's own account.",
  server_changed: "This server no longer connects each person's own account.",
  sign_in_not_served: "This deployment does not serve this app's sign-in.",
  server_disabled:
    "This MCP server is disabled. You can still disconnect your account.",
};

// An account kept on a server this release does not connect (Microsoft's
// hold, or a pilot connector the gateway does not serve): the shared chip
// says what it is, and this line how to remove it.
const NOT_SERVED_ACCOUNT = "Disconnect removes it.";
// Such an account that also needs a new sign-in (a grant the update stopped),
// which the hold keeps from starting. The token fetch's refusal says the same.
const STOPPED_ACCOUNT =
  "This connection stopped working after an update and cannot be connected again in this release; Disconnect removes it.";

// A refused start, by the API's code, as what happened and what to do next.
// The hold's reason covers a Microsoft app and a pilot app the gateway does
// not serve; the control plane's sentence for either is this one.
const REFUSED = {
  microsoft_coming_soon:
    "Connections to this app are not available in this release.",
  binding_mismatch:
    "The link you followed was made for someone else. Connect starts your own account instead.",
  binding_invalid:
    "The link you followed is not valid or has expired. Connect starts your own account instead.",
  not_member: "You are no longer a member of this organization.",
  server_not_per_user:
    "This server no longer connects each person's own account.",
  server_not_found: "This server is no longer in your organization.",
  oauth_client_unavailable:
    "This server refused the available OAuth client. An Owner or Admin should check the app, any installed app and the server's sign-in methods.",
  individual_required: "Sign in with your own individual account to connect.",
  cleanup_pending: "Retry disconnect cleanup before connecting again.",
  connector_oauth_org_client_required:
    "This app signs in only through your organization's own OAuth app registration with its vendor. An Owner or Admin must register it under Connectors first.",
  connector_oauth_client_unreadable:
    "Your organization's OAuth app for this server cannot be read. An Owner or Admin must replace it first.",
  discovery_failed:
    "Future AGI could not read this server's sign-in settings. Try again later.",
  discovery_refused:
    "This server's sign-in address is not allowed on this deployment.",
};
const BINDING_REFUSALS = new Set(["binding_mismatch", "binding_invalid"]);

function refusedText(err) {
  if (REFUSED[err?.code]) return REFUSED[err.code];
  const reason = typeof err?.message === "string" ? err.message.trim() : "";
  if (!reason) return "The sign-in did not start.";
  return `The sign-in did not start: ${reason}${/[.!?]$/.test(reason) ? "" : "."}`;
}

function statusOf(connection, readiness) {
  if (readiness.confirmed) return { tone: "healthy", label: "Connected" };
  const label = READINESS_LABELS[readiness.status];
  return (
    STATUS[connection.status] ||
    (label ? { tone: "neutral", label } : NOT_CONNECTED)
  );
}

function connectLabel(connection) {
  if (connection.status && connection.status !== "revoked") {
    return "Connect again";
  }
  return "Connect";
}

function connectName(connection, label) {
  const again = connectLabel(connection) === "Connect again" ? " again" : "";
  return `Connect your account on ${label}${again}`;
}

// Every member manages only their own accounts; Connect is explicit.
export default function MyConnections({
  connections: allConnections,
  landing,
  onBindingSpent,
  loading = false,
  failed = false,
  retrying = false,
  onRetry,
  appNames = {},
  readinessByServer,
  oauthSignInReleased = true,
  removalHeld,
  appVendors = {},
  stale = false,
  accountScope,
  onOwnRemoval,
}) {
  const headingId = useId();
  // An account an open app drawer speaks for (its disconnect's one banner)
  // is not listed here as well.
  const { held } = useAccountsHeldByDrawer();
  const leftList = useAccountLeftList(accountScope);
  const unsettled = allConnections.filter(
    (connection) => !leftList(connection),
  );
  const connections = unsettled.filter(
    (connection) => !held.includes(connection.server_id),
  );
  const [confirming, setConfirming] = useState(null);
  const [refusals, setRefusals] = useState({});
  const [outcomes, setOutcomes] = useState({});
  const dispatching = useRef(false);
  const disconnect = useDisconnectAccount();
  const refreshing = loading || retrying;
  const accountsUnavailable = refreshing || failed;
  const startScope =
    oauthSignInReleased && !accountsUnavailable
      ? JSON.stringify(
          connections
            .filter((connection) => !removalHeld?.has(connection.server_id))
            .map((connection) => [
              connection.server_id,
              connection.start_url,
              connection.status,
              connection.cleanup_pending,
            ]),
        )
      : null;
  const { start, pending } = useStartConnect(startScope);
  // The sign-in that waits for the person's yes to leave for its page. It ends
  // with the accounts it was started from, and with this list.
  const [departure, setDeparture] = useState(null);
  const answer = useRef(null);
  const answerDeparture = (leaves) => {
    answer.current?.(leaves);
    answer.current = null;
    setDeparture(null);
  };
  useEffect(
    () => () => {
      answer.current?.(false);
      answer.current = null;
      setDeparture(null);
    },
    [startScope],
  );
  const landedId = landing?.serverId || null;
  // The app's name for a server, as the catalog named it; a server no
  // catalog app owns (a custom MCP server) keeps the id its admin gave it.
  const labelOf = (serverId) => appNames[serverId] || serverId;
  const landedRow = connections.find((c) => c.server_id === landedId);
  const outcomeFor = (row, id) =>
    currentOwnRemoval(accountsUnavailable || stale ? null : row, outcomes[id]);
  const record = (connection, response, refused = false) => {
    const id = connection.server_id;
    const outcome = { response, refused, connectedAt: connection.connected_at };
    onOwnRemoval?.(id, outcome);
    setOutcomes((current) => ({ ...current, [id]: outcome }));
  };
  const cleanupFor = (row, id) =>
    ownCleanupState(
      accountsUnavailable ? null : row,
      outcomeFor(row, id)?.response,
    );

  // A confirmation belongs to the account snapshot that opened it. A
  // cleanup retry needs fresh evidence even if the row itself didn't change.
  const confirmationCurrent =
    confirming &&
    !accountsUnavailable &&
    !(confirming.retry && stale) &&
    connections.includes(confirming.connection);
  useEffect(() => {
    if (confirming && !confirmationCurrent) setConfirming(null);
  }, [confirming, confirmationCurrent]);

  const connect = async (connection) => {
    if (
      !oauthSignInReleased ||
      accountsUnavailable ||
      removalHeld?.has(connection.server_id) ||
      cleanupFor(connection, connection.server_id) ||
      !serverStartTarget(connection.start_url, connection.server_id)
    )
      return;
    const binding =
      landedId === connection.server_id ? landing?.binding || null : null;
    setRefusals((current) => ({ ...current, [connection.server_id]: null }));
    try {
      await start(connection, binding, {
        mayLeave: (hosts) =>
          new Promise((resolve) => {
            answer.current = resolve;
            setDeparture({ id: connection.server_id, ...hosts });
          }),
      });
    } catch (err) {
      if (binding && BINDING_REFUSALS.has(err?.code)) onBindingSpent();
      setRefusals((current) => ({
        ...current,
        [connection.server_id]: refusedText(err),
      }));
    }
  };

  const confirm = async () => {
    if (dispatching.current) return;
    if (!confirmationCurrent) {
      setConfirming(null);
      return;
    }
    const { connection, target } = confirming;
    const id = connection.server_id;
    dispatching.current = true;
    try {
      const result = await disconnect.mutateAsync({ url: target });
      const response =
        result?.server_id === id && result?.disconnected === true ? result : {};
      record(connection, response);
    } catch (err) {
      const refused =
        err?.status === false && [400, 403, 404, 409].includes(err.statusCode);
      record(connection, refused ? null : {}, refused);
    } finally {
      dispatching.current = false;
      setConfirming(null);
    }
  };

  // Keep a result even if the old row left. An open app drawer owns its own display.
  const leaving = Object.keys(outcomes).filter(
    (id) =>
      !held.includes(id) && !connections.some((row) => row.server_id === id),
  );
  if (
    !connections.length &&
    !leaving.length &&
    !loading &&
    !failed &&
    !landedId
  )
    return null;

  const renderOutcome = (id, row, blocked, standalone = false) => {
    const { response, refused } = outcomeFor(row, id) || {};
    const vendor = vendorCleanupWarning(
      (!accountsUnavailable && row?.upstream_revocation) ||
        response?.upstream_revocation,
      appVendors[id],
    );
    if (!response && !blocked && !vendor && !refused) return null;
    const needsCheck =
      blocked &&
      !refused &&
      (accountsUnavailable ||
        stale ||
        !ownDisconnectTarget(row?.disconnect_url, id));
    return (
      <Alert
        severity={refused ? "error" : blocked || vendor ? "warning" : "success"}
        role={refused || blocked || vendor ? "alert" : "status"}
      >
        {refused && (
          <Typography>{`Your saved sign-in for ${labelOf(id)} could not be removed.`}</Typography>
        )}
        {response?.disconnected === true && (
          <Typography>{`Your saved sign-in for ${labelOf(id)} was removed.`}</Typography>
        )}
        {!refused && blocked && (
          <Typography>
            {blocked === "gateway"
              ? gatewayCleanupWarning(appNames[id])
              : OWN_DISCONNECT_UNKNOWN}
          </Typography>
        )}
        {vendor && <Typography>{vendor}</Typography>}
        {needsCheck && (
          <Button variant="outlined" onClick={onRetry} disabled={refreshing}>
            Check again
          </Button>
        )}
        {standalone && !blocked && (
          <Button
            variant="outlined"
            onClick={() =>
              setOutcomes((current) => {
                const next = { ...current };
                delete next[id];
                return next;
              })
            }
          >
            Dismiss
          </Button>
        )}
      </Alert>
    );
  };

  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      aria-busy={refreshing}
      data-testid="my-connections"
      sx={{ display: "flex", flexDirection: "column", gap: 1, mb: 2 }}
    >
      <Box>
        <Typography
          id={headingId}
          component="h2"
          typography="s1"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          Your accounts
        </Typography>
        <Typography typography="s2" color="text.secondary">
          Your own accounts on your organization&apos;s MCP servers, used only
          by your agents.
        </Typography>
      </Box>

      {loading && (
        <Typography typography="s2" role="status">
          Loading your accounts...
        </Typography>
      )}
      {failed && (
        <Box>
          <Typography typography="s2" color="error.main" role="alert">
            Your accounts could not be loaded.
            {landedId && " Your connect link is kept for retry."}
            {connections.length > 0 &&
              " The accounts below are from the last successful read."}
          </Typography>
          <Button
            variant="outlined"
            onClick={onRetry}
            disabled={retrying}
            aria-label="Retry your accounts"
          >
            Retry
          </Button>
        </Box>
      )}
      {landedId && !landedRow && !loading && !failed && (
        <Typography typography="s2" color="text.secondary" role="status">
          The link you followed names an MCP server with no account for you to
          connect here.
        </Typography>
      )}

      {leaving.map((id) => {
        const row = allConnections.find((entry) => entry.server_id === id);
        return (
          <Box key={id}>
            {renderOutcome(id, row, cleanupFor(row, id), true)}
          </Box>
        );
      })}

      {connections.length > 0 && (
        <Box
          component="ul"
          sx={{
            listStyle: "none",
            m: 0,
            p: 0,
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          {connections.map((connection, index) => {
            const id = connection.server_id;
            const orgRemovalHeld = removalHeld?.has(id);
            const blocked = cleanupFor(connection, id);
            const ready =
              connection.start?.state === "ready" &&
              Boolean(serverStartTarget(connection.start_url, id));
            const readiness =
              readinessByServer?.get(id) ||
              accountReadiness(connection, {
                current: !accountsUnavailable && !stale,
              });
            const state = refreshing
              ? { tone: "neutral", label: "Updating..." }
              : failed
                ? { tone: "warning", label: "Status unavailable" }
                : blocked
                  ? { tone: "warning", label: UNFINISHED_LABEL }
                  : orgRemovalHeld
                    ? { tone: "warning", label: "Removal not confirmed" }
                    : statusOf(connection, readiness);
            const offerConnect =
              oauthSignInReleased &&
              ready &&
              connection.connected !== true &&
              !blocked &&
              !orgRemovalHeld &&
              readiness.status !== READINESS_STATUS.ACCOUNT_SAVED;
            const reason = connection.start?.reason;
            const unproven =
              readiness.stored && reason === "client_not_confirmed";
            const disconnectUrl = ownDisconnectTarget(
              connection.disconnect_url,
              id,
            );
            const offerDisconnect =
              disconnectUrl &&
              !(blocked && stale) &&
              (blocked ||
                (!orgRemovalHeld && !outcomeFor(connection, id)?.response));
            const afterRemoval =
              outcomeFor(connection, id)?.response?.disconnected === true;
            const why =
              ready || unproven
                ? null
                : reason === "microsoft_coming_soon" && disconnectUrl
                  ? connection.status === "needs_reauth"
                    ? STOPPED_ACCOUNT
                    : NOT_SERVED_ACCOUNT
                  : NOT_STARTABLE[reason];
            // A server this release does not connect reads the product's
            // shared line on its own chip, under the account's status; an
            // account kept there also says how to remove it.
            const notInRelease =
              why === NOT_IN_RELEASE || why === NOT_SERVED_ACCOUNT;
            const landed = landedId === id;
            return (
              <Box
                component="li"
                key={id}
                data-testid={`my-connection-${id}`}
                aria-current={landed ? "true" : undefined}
                sx={{
                  display: "flex",
                  flexDirection: "column",
                  gap: 0.5,
                  px: 1.5,
                  py: 1,
                  borderTop: index ? 1 : 0,
                  borderColor: "divider",
                  ...(landed && {
                    outline: 2,
                    outlineColor: "primary.main",
                    outlineOffset: -2,
                    borderRadius: 1,
                  }),
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    gap: 1,
                    alignItems: "center",
                    justifyContent: "space-between",
                    flexWrap: "wrap",
                  }}
                >
                  <Typography
                    typography="s2_1"
                    color="text.primary"
                    sx={{ overflowWrap: "anywhere", minWidth: 0 }}
                  >
                    {labelOf(id)}
                  </Typography>
                  <Box
                    sx={{
                      display: "flex",
                      gap: 1,
                      alignItems: "center",
                      flexShrink: 0,
                    }}
                  >
                    <GatewayStatusChip
                      tone={state.tone}
                      label={state.label}
                      showIcon={false}
                    />
                    {offerConnect && (
                      <Button
                        size="small"
                        variant="outlined"
                        aria-label={
                          afterRemoval
                            ? signInActionLabel(labelOf(id))
                            : connectName(connection, labelOf(id))
                        }
                        disabled={accountsUnavailable || pending === id}
                        onClick={() => connect(connection)}
                      >
                        {afterRemoval
                          ? signInActionLabel(labelOf(id))
                          : connectLabel(connection)}
                      </Button>
                    )}
                    {offerDisconnect && (
                      <Button
                        size="small"
                        variant="outlined"
                        color="inherit"
                        aria-label={
                          blocked
                            ? `${RETRY_DISCONNECT} on ${labelOf(id)}`
                            : `Disconnect your account on ${labelOf(id)}`
                        }
                        disabled={accountsUnavailable || disconnect.isPending}
                        onClick={() =>
                          setConfirming({
                            connection,
                            target: disconnectUrl,
                            retry: Boolean(blocked),
                          })
                        }
                      >
                        {blocked ? RETRY_DISCONNECT : "Disconnect your account"}
                      </Button>
                    )}
                  </Box>
                </Box>
                {!accountsUnavailable && readiness.detail && !blocked && (
                  <Typography typography="s2" color="text.secondary">
                    {readiness.detail}
                  </Typography>
                )}
                {landed && offerConnect && (
                  <Typography typography="s2" color="text.secondary">
                    You followed a link to connect your account on this server.
                    It connects when you choose Connect.
                  </Typography>
                )}
                {notInRelease && (
                  <Box>
                    <NotInReleaseChip />
                  </Box>
                )}
                {why && why !== NOT_IN_RELEASE && (
                  <Typography typography="s2" color="text.secondary">
                    {why}
                  </Typography>
                )}
                {renderOutcome(id, connection, blocked)}
                {refusals[id] && (
                  <Typography typography="s2" color="error.main" role="alert">
                    {refusals[id]}
                  </Typography>
                )}
              </Box>
            );
          })}
        </Box>
      )}

      <ConfirmDialog
        open={Boolean(departure)}
        onClose={() => answerDeparture(false)}
        onConfirm={() => answerDeparture(true)}
        title={departure ? `Sign in to ${labelOf(departure.id)}?` : ""}
        message={
          departure
            ? `You sign in at ${departure.page}. ${
                departure.server
                  ? `The server at ${departure.server} gets the access. `
                  : ""
              }${LEAVE_WARNING}`
            : ""
        }
        confirmLabel="Continue"
      />
      <ConfirmDialog
        open={Boolean(confirming)}
        onClose={() => setConfirming(null)}
        onConfirm={confirm}
        title={
          confirming
            ? `Disconnect your account on ${labelOf(confirming.connection.server_id)}?`
            : ""
        }
        message={confirming ? OWN_DISCONNECT_SCOPE : ""}
        confirmLabel="Disconnect your account"
        confirmColor="error"
        isLoading={disconnect.isPending}
      />
    </Box>
  );
}

MyConnections.propTypes = {
  connections: PropTypes.arrayOf(
    PropTypes.shape({
      server_id: PropTypes.string.isRequired,
      connected: PropTypes.bool,
      cleanup_pending: PropTypes.bool,
      status: PropTypes.string,
      start: PropTypes.shape({
        state: PropTypes.string,
        reason: PropTypes.string,
      }),
      start_url: PropTypes.string,
      disconnect_url: PropTypes.string,
    }),
  ).isRequired,
  landing: PropTypes.shape({
    serverId: PropTypes.string,
    binding: PropTypes.string,
  }),
  onBindingSpent: PropTypes.func.isRequired,
  loading: PropTypes.bool,
  failed: PropTypes.bool,
  retrying: PropTypes.bool,
  onRetry: PropTypes.func,
  appNames: PropTypes.objectOf(PropTypes.string),
  readinessByServer: PropTypes.instanceOf(Map),
  oauthSignInReleased: PropTypes.bool,
  removalHeld: PropTypes.instanceOf(Map),
  appVendors: PropTypes.objectOf(PropTypes.string),
  stale: PropTypes.bool,
  accountScope: PropTypes.object,
  onOwnRemoval: PropTypes.func,
};
