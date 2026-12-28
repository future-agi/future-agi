import React, { useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import ConfirmDialog from "src/sections/gateway/components/ConfirmDialog";

import { GatewayStatusChip } from "../../components/frame";
import { serverDisconnectTarget } from "../connect-flow";
import {
  APP_STATUS,
  READINESS_LABELS,
  READINESS_STATUS,
} from "../catalog-model";
import { useDisconnectAccount } from "../hooks/useConnectorCatalog";
import { useHoldAccountsWhile } from "../hooks/useMyConnections";
import { noticeRole } from "../notify";
import { accountDisconnectResult } from "../signin-result";
import {
  currentOwnRemoval,
  disconnectConfirmText,
  gatewayCleanupWarning,
  OWN_DISCONNECT_SCOPE,
  OWN_DISCONNECT_UNKNOWN,
  ownCleanupState,
  ownDisconnectTarget,
  vendorCleanupWarning,
} from "./connection-cleanup";

// An account's state as the vault keeps it, on the gateway status chip.
const STATES = {
  needs_reauth: { tone: "warning", label: "Needs a new sign-in" },
  expired: { tone: "warning", label: "Expired" },
  revoked: { tone: "neutral", label: "Disconnected" },
};

function whose(account) {
  if (account.mine === true) return "Your account";
  if (account.scope === "shared") return "Shared by the organization";
  return "A member's account";
}

// Members manage their own account from Your accounts. Preserve the
// authorized account actions in an Admin drawer, bound to its server.
function disconnectTarget(account, canManage, serverId) {
  if (!canManage) return null;
  return account.mine === true
    ? ownDisconnectTarget(account.disconnect_url, serverId)
    : serverDisconnectTarget(account.disconnect_url, serverId);
}

function wording(app, account) {
  if (account.mine === true) {
    return {
      title: `Disconnect your account on ${app.name}?`,
      subject: "Your account",
    };
  }
  if (account.scope === "shared") {
    return {
      title: `Disconnect the organization's ${app.name} account?`,
      done: `The organization's ${app.name} account is disconnected.`,
      subject: `The organization's ${app.name} account`,
    };
  }
  return {
    title: `Disconnect ${account.label}?`,
    done: `${account.label} is disconnected.`,
    subject: account.label,
  };
}

// The accounts on an added sign-in app this user may see (the server's
// `accounts`, connect-flow.js): each with whose it is and its state, and a
// Disconnect where the API names one this user may follow. Disconnecting
// requests removal of the stored sign-in; it does not confirm gateway cleanup.
// `help` is the provider's sign-in help (what Disconnect cannot do, for one),
// shown beside the Disconnect buttons; a Configure OAuth panel in the same
// drawer shows it as well.
export default function SignInAccounts({
  app,
  server,
  canManage,
  help,
  readiness,
  ownRead,
}) {
  const headingId = useId();
  const [confirming, setConfirming] = useState(null);
  const disconnect = useDisconnectAccount();
  const inFlight = useRef(false);
  const [ownOutcome, setOwnOutcome] = useState(null);
  // A disconnect whose cleanup is not confirmed yet, on this server: the
  // section says so, with Retry disconnect where there is one, until the
  // gateway and the vendor confirm it.
  const [cleanup, setCleanup] = useState(null);
  // Any other outcome of a disconnect here (done, or refused), said in this
  // section once, never in a toast over the drawer.
  const [outcome, setOutcome] = useState(null);
  const serverId = server?.server_id;
  const pending = cleanup && cleanup.serverId === serverId ? cleanup : null;
  const shown = outcome && outcome.serverId === serverId ? outcome : null;
  const ownCurrent =
    ownRead?.isSuccess && !ownRead.isFetching && !ownRead.isStale;
  const ownRow = ownCurrent
    ? ownRead.data?.find((row) => row.server_id === serverId)
    : null;
  const own =
    ownOutcome?.serverId === serverId
      ? currentOwnRemoval(ownRow, ownOutcome)
      : null;
  const ownBlocked =
    own && !own.refused ? ownCleanupState(ownRow, own.response) : null;
  const ownVendorWarning =
    own &&
    vendorCleanupWarning(
      ownRow?.upstream_revocation || own.response?.upstream_revocation,
      app.vendor?.name || app.name,
    );
  const ownRetry =
    ownBlocked && ownDisconnectTarget(ownRow?.disconnect_url, serverId);
  useHoldAccountsWhile(
    own && (ownBlocked || ownVendorWarning) ? [serverId] : [],
  );
  const accounts = Array.isArray(server?.accounts)
    ? server.accounts.filter((account) =>
        server.credential_mode === "shared"
          ? account?.scope === "shared"
          : account?.mine === true,
      )
    : [];
  if (!accounts.length && !pending && !shown && !own) return null;

  // One result, as for removing the app: the answer and the reader's own
  // accounts read again after it, never a success beside a warning.
  const settle = (account, result, url) => {
    const { done, subject } = wording(app, account);
    const said = accountDisconnectResult(result, app.name, {
      done,
      subject,
      serverId,
      url,
    });
    setCleanup(said.pending ? { serverId, account, said } : null);
    setOutcome(
      said.pending
        ? null
        : { serverId, message: said.message, severity: "success" },
    );
  };
  const refused = (account, err) =>
    setOutcome({
      serverId,
      message:
        err?.message ||
        `${wording(app, account).subject} could not be disconnected.`,
      severity: "error",
    });

  // Retry disconnect asks again at the account's disconnect, on the API's
  // own sign-in path, then says the one result.
  const retryTarget =
    (pending?.said.retry || [])
      .map((row) => serverDisconnectTarget(row.disconnect_url, serverId))
      .find(Boolean) || null;
  const retry = async () => {
    const { account } = pending;
    try {
      const result = await disconnect.mutateAsync({ url: retryTarget });
      settle(account, result, account.disconnect_url);
    } catch (err) {
      refused(account, err);
    }
  };

  const performOwnDisconnect = async (target) => {
    if (!target || inFlight.current) return;
    inFlight.current = true;
    try {
      const response = await disconnect.mutateAsync({ url: target });
      setOwnOutcome({
        serverId,
        connectedAt: ownRow?.connected_at,
        response:
          response?.server_id === serverId && response.disconnected === true
            ? response
            : {},
      });
    } catch (err) {
      setOwnOutcome({
        serverId,
        connectedAt: ownRow?.connected_at,
        response: {},
        refused:
          err?.status === false &&
          [400, 403, 404, 409].includes(err.statusCode),
      });
    } finally {
      setConfirming(null);
      inFlight.current = false;
    }
  };
  const confirm = async () => {
    const { account, target } = confirming;
    if (account.mine === true) {
      if (accounts.includes(account) && ownCurrent)
        await performOwnDisconnect(target);
      else setConfirming(null);
      return;
    }
    try {
      const result = await disconnect.mutateAsync({ url: target });
      setConfirming(null);
      settle(account, result, account.disconnect_url);
    } catch (err) {
      setConfirming(null);
      refused(account, err);
    }
  };

  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Typography
        id={headingId}
        component="h3"
        typography="s1"
        fontWeight="fontWeightMedium"
        color="text.primary"
      >
        Accounts
      </Typography>
      {help && (
        <Typography typography="s2" color="text.secondary">
          {help}
        </Typography>
      )}
      {own && (
        <Alert
          severity={
            own.refused
              ? "error"
              : ownBlocked || ownVendorWarning
                ? "warning"
                : "success"
          }
          role={
            own.refused || ownBlocked || ownVendorWarning ? "alert" : "status"
          }
        >
          {own.refused && (
            <Typography>{`Your saved sign-in for ${app.name} could not be removed.`}</Typography>
          )}
          {own.response.disconnected === true && (
            <Typography>{`Your saved sign-in for ${app.name} was removed.`}</Typography>
          )}
          {ownBlocked && (
            <Typography>
              {ownBlocked === "gateway"
                ? gatewayCleanupWarning(app.name)
                : OWN_DISCONNECT_UNKNOWN}
            </Typography>
          )}
          {ownVendorWarning && <Typography>{ownVendorWarning}</Typography>}
          {ownBlocked &&
            (ownRetry ? (
              <Button
                variant="outlined"
                disabled={disconnect.isPending}
                onClick={() => performOwnDisconnect(ownRetry)}
              >
                Retry disconnect
              </Button>
            ) : (
              <Button
                variant="outlined"
                disabled={ownRead?.isFetching}
                onClick={() => ownRead?.refetch()}
              >
                Check again
              </Button>
            ))}
        </Alert>
      )}
      {shown && (
        <Alert severity={shown.severity} role={noticeRole(shown.severity)}>
          {shown.message}
        </Alert>
      )}
      {pending && (
        <Alert severity="warning">
          <AlertTitle>{pending.said.title}</AlertTitle>
          {pending.said.detail}
          {retryTarget && (
            <Box sx={{ mt: 1 }}>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={disconnect.isPending}
                onClick={retry}
              >
                Retry disconnect
              </Button>
            </Box>
          )}
        </Alert>
      )}
      <Box
        component="ul"
        hidden={!accounts.length}
        sx={{
          listStyle: "none",
          m: 0,
          p: 0,
          border: 1,
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        {accounts.map((account, index) => {
          const belongs =
            readiness &&
            (readiness.method === "shared_oauth"
              ? account.scope === "shared"
              : account.mine === true);
          const state =
            STATES[account.status] ||
            (belongs && readiness.confirmed
              ? { tone: "healthy", label: "Connected" }
              : {
                  tone: "neutral",
                  label:
                    READINESS_LABELS[belongs && readiness.status] ||
                    READINESS_LABELS[READINESS_STATUS.UNCHECKED],
                });
          const target = disconnectTarget(account, canManage, serverId);
          // The API names no person for the organization's one account.
          const name = account.label || `${app.name} account`;
          return (
            <Box
              component="li"
              key={account.id || index}
              sx={{
                display: "flex",
                gap: 1,
                alignItems: "center",
                justifyContent: "space-between",
                px: 1.5,
                py: 1,
                borderTop: index ? 1 : 0,
                borderColor: "divider",
              }}
            >
              <Box sx={{ minWidth: 0 }}>
                <Typography
                  typography="s2_1"
                  color="text.primary"
                  sx={{ overflowWrap: "anywhere" }}
                >
                  {name}
                </Typography>
                <Typography typography="s2" color="text.secondary">
                  {whose(account)}
                </Typography>
                {belongs &&
                  readiness.status !== APP_STATUS.CONNECTED &&
                  readiness.detail && (
                    <Typography typography="s2" color="text.secondary">
                      {readiness.detail}
                    </Typography>
                  )}
              </Box>
              <Box
                sx={{
                  display: "flex",
                  gap: 1,
                  alignItems: "center",
                  flexShrink: 0,
                }}
              >
                {state && (
                  <GatewayStatusChip
                    tone={state.tone}
                    label={state.label}
                    showIcon={false}
                  />
                )}
                {target && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    aria-label={`Disconnect ${name}`}
                    disabled={
                      (account.mine === true && !ownCurrent) ||
                      disconnect.isPending
                    }
                    onClick={() => setConfirming({ account, target })}
                  >
                    {account.mine === true
                      ? "Disconnect your account"
                      : "Disconnect"}
                  </Button>
                )}
              </Box>
            </Box>
          );
        })}
      </Box>

      <ConfirmDialog
        open={Boolean(confirming)}
        onClose={() => setConfirming(null)}
        onConfirm={confirm}
        title={confirming ? wording(app, confirming.account).title : ""}
        message={
          confirming?.account.mine === true
            ? OWN_DISCONNECT_SCOPE
            : disconnectConfirmText(app.name)
        }
        confirmLabel={
          confirming?.account.mine === true
            ? "Disconnect your account"
            : "Disconnect"
        }
        isLoading={disconnect.isPending}
        confirmColor="error"
      />
    </Box>
  );
}

SignInAccounts.propTypes = {
  readiness: PropTypes.object,
  ownRead: PropTypes.object,
  app: PropTypes.shape({
    name: PropTypes.string.isRequired,
    vendor: PropTypes.shape({ name: PropTypes.string }),
  }).isRequired,
  server: PropTypes.shape({
    server_id: PropTypes.string,
    credential_mode: PropTypes.string,
    accounts: PropTypes.arrayOf(
      PropTypes.shape({
        id: PropTypes.string,
        scope: PropTypes.string,
        label: PropTypes.string,
        mine: PropTypes.bool,
        status: PropTypes.string,
        disconnect_url: PropTypes.string,
      }),
    ),
  }),
  canManage: PropTypes.bool.isRequired,
  help: PropTypes.string,
};
