import { useCallback, useContext, useSyncExternalStore } from "react";
import { QueryClientContext } from "@tanstack/react-query";

import { APP_STATUS, isSignInServer } from "./catalog-model";
import { serverDisconnectTarget } from "./connect-flow";
import {
  cleanupNotice,
  disconnectEndState,
  disconnectUnfinished,
  isSettledAccount,
  ownCleanupState,
  UNFINISHED_LABEL,
  unfinishedText,
} from "./components/connection-cleanup";

// What the console says when the sign-in's callback page sends the browser
// back (?app=<id>&signin=<reason>): once, in words, and only for a reason the
// callback names. The reason is spent as soon as it is said.
export const SIGN_IN_PARAM = "signin";

export function signInResult(reason, appName) {
  switch (reason) {
    case "connected":
      return { message: `Signed in to ${appName}.`, variant: "success" };
    case "denied":
      return {
        message: `You declined access to ${appName}; nothing was connected.`,
        variant: "info",
      };
    case "gateway_unreachable":
      return {
        message: `Signed in to ${appName}, but the gateway could not be reached. Ask your admin to check the gateway connection.`,
        variant: "warning",
      };
    case "client_refused":
      return {
        message: `${appName} is not connected. It did not recognise the OAuth app this sign-in used; start it again, or ask an admin to check the app in OAuth app setup.`,
        variant: "warning",
      };
    case "":
    case null:
    case undefined:
      return null;
    default:
      return {
        message: `${appName} is not connected. The sign-in did not finish; start it again.`,
        variant: "warning",
      };
  }
}

export const SIGN_IN_STORAGE_UNCHECKED =
  "We couldn't check whether your sign-in was saved.";

const DID_NOT_FINISH =
  "This sign-in did not finish. It did not connect a new account.";
const START_NEW = "The sign-in didn't finish. Start a new sign-in.";
const RETURN_FAILURES = {
  denied: DID_NOT_FINISH,
  invalid_response: START_NEW,
  issuer_mismatch: START_NEW,
  exchange_failed: START_NEW,
  connect_cancelled: "Sign-in setup changed. Start a new sign-in.",
  server_changed: "Sign-in setup changed. Start a new sign-in.",
  client_changed: "Sign-in setup changed. Start a new sign-in.",
  not_member:
    "You aren't a member of this organization. Ask an admin for access.",
  individual_required: "Start from your own signed-in session.",
  not_admin: "Only an Owner or Admin signs in the organization's account.",
  confirm_required: "The organization has not confirmed this connection.",
  cleanup_pending:
    "Wait for the previous disconnect to finish before signing in again.",
};
const STORAGE_HINTS = new Set([
  "saved",
  "gateway_unreachable",
  "connected",
  "failed",
]);

// These hints carry no attributed completion receipt. Even a new-looking
// account read cannot tell whether this attempt wrote that grant. Spend the
// hint once without touching the app deep link or the rest of the address.
export function catalogSignInReturn(
  params,
  { released = true, appName = "this app" } = {},
) {
  const reason = params.get(SIGN_IN_PARAM);
  if (reason === null) return null;
  const next = new URLSearchParams(params);
  next.delete(SIGN_IN_PARAM);
  let message;
  let variant = "info";
  if (released) {
    if (STORAGE_HINTS.has(reason)) message = SIGN_IN_STORAGE_UNCHECKED;
    else if (reason === "access_denied") {
      message = `You declined access to ${appName}. This sign-in did not connect a new account.`;
    } else if (reason === "client_refused") {
      message = `${appName} didn't accept the OAuth app used for this sign-in. Ask an admin to check the setup.`;
      variant = "warning";
    } else if (Object.hasOwn(RETURN_FAILURES, reason)) {
      message = RETURN_FAILURES[reason];
      if (reason !== "denied") variant = "warning";
    }
  }
  return { reason, next, notice: message ? { message, variant } : null };
}

const RESUME_KEY = "connectorSignInResume";
const RESUME_LIFETIME = 10 * 60 * 1000;

export function markSignInResume({ orgId, viewerId, appId, methodScope }) {
  if (!orgId || !viewerId || !appId || !methodScope) return;
  const history = window.history;
  // Keep the router's history entry intact. Never store the vendor URL,
  // credentials, callback parameters or any claimed outcome.
  history.replaceState(
    {
      ...history.state,
      [RESUME_KEY]: {
        orgId,
        viewerId,
        appId,
        methodScope,
        startedAt: Date.now(),
      },
    },
    "",
  );
}

export function spendSignInResume({ orgId, viewerId, appId, methodScope }) {
  const history = window.history;
  if (!history.state?.[RESUME_KEY]) return false;
  const { [RESUME_KEY]: marker, ...state } = history.state;
  history.replaceState(state, "");
  const age = Date.now() - marker.startedAt;
  return Boolean(
    orgId &&
      viewerId &&
      appId &&
      methodScope &&
      marker.orgId === orgId &&
      marker.viewerId === viewerId &&
      marker.appId === appId &&
      marker.methodScope === methodScope &&
      age >= 0 &&
      age < RESUME_LIFETIME,
  );
}

// Normalize the existing own-account channel refusal into the shared
// readiness input. A return query is never evidence of a gateway blocker.
export function scopedOAuthAccount(row) {
  return row?.start?.reason === "per_user_channel_off"
    ? { ...row, start: { ...row.start, reason: "gateway_unavailable" } }
    : row;
}

export function ownGrantScope(row, orgId, viewerId) {
  if (!row?.server_id) return null;
  return JSON.stringify([
    orgId,
    viewerId,
    row.server_id,
    row.connected_at,
    row.rotated_at,
  ]);
}

const VENDOR_UNCONFIRMED = new Set(["pending", "unconfirmed"]);

// The vendor has not confirmed that it removed access to the account.
function vendorPending(row) {
  return VENDOR_UNCONFIRMED.has(row.upstream_revocation);
}

// An account whose cleanup is not confirmed: gateway cleanup is pending, or
// the vendor has not confirmed that it removed access. "Your accounts" may
// no longer list it (a vendor that has not answered needs nothing from the
// person), but the disconnect is not done until the vendor confirms.
function unfinished(row) {
  return row.cleanup_pending === true || vendorPending(row);
}

// The "Your accounts" chip for a disconnected account that is not unfinished
// (MyConnections.jsx, for a revoked account).
const DISCONNECTED_LABEL = "Disconnected";

// The one warning while a disconnect is not confirmed, or null when it is.
// `open` are the unfinished accounts. `left` is an account whose disconnect
// is unfinished (disconnectEndState): the warning is then that end state, in
// the words and under the label its row in "Your accounts" says. Otherwise
// only the vendor has not confirmed it removed access: the title names the
// app, under the row's own label, and the detail says where to remove
// access. `retry` are the accounts Retry disconnect asks again for, once per
// disconnect URL. `subject` names the account disconnected, when it is not
// the reader's own.
function pendingResult(open, appName, subject, left = null) {
  if (!left && !open.length) return null;
  const first = open.find(vendorPending) || open[0];
  const title = left
    ? UNFINISHED_LABEL
    : `${appName || "This app"} has not confirmed it removed access`;
  const detail = left
    ? unfinishedText(appName, left.upstream_revocation, subject)
    : cleanupNotice(
        first.upstream_revocation,
        first.cleanup_pending === true,
        appName,
        subject,
      );
  const urls = new Set();
  return {
    title,
    label: left ? UNFINISHED_LABEL : DISCONNECTED_LABEL,
    detail,
    message: `${title}. ${detail}`,
    variant: "warning",
    pending: true,
    retry: open.filter((row) => {
      if (row.cleanup_pending !== true || !row.disconnect_url) return false;
      if (urls.has(row.disconnect_url)) return false;
      urls.add(row.disconnect_url);
      return true;
    }),
  };
}

// One result for a removal. `accounts` are the reader's accounts as read
// again after the removal ("Your accounts"); those on the removed servers
// (the ones the result names, and `servers`) count. While one of them is
// unfinished (disconnectEndState: its cleanup still pending), the result is
// that state, in the words its row in "Your accounts" says, with Retry
// disconnect as its one action (`unfinished`, `label`). Otherwise the app is
// disconnected in the console, and the drawer settles on Not connected. The
// outcome says when the gateway may still have access, and a separate
// vendor note says what the person can do if revocation was not confirmed.
// `retry` are the accounts whose gateway cleanup can be asked again, once
// per disconnect URL.
export function removalResult(
  result,
  appName,
  {
    accounts = [],
    servers = [],
    requireGatewayConfirmation = false,
    requireRetryAuthority = false,
  } = {},
) {
  const ids = new Set([...(result?.removed_servers || []), ...servers]);
  const open = (Array.isArray(accounts) ? accounts : []).filter(
    (row) => ids.has(row.server_id) && unfinished(row),
  );
  const gatewaySynced = requireGatewayConfirmation
    ? result?.gateway_synced === true
    : result?.gateway_synced !== false;
  const urls = new Set();
  const retry = open.filter((row) => {
    if (row.cleanup_pending !== true || !row.disconnect_url) return false;
    if (
      requireRetryAuthority &&
      !serverDisconnectTarget(row.disconnect_url, row.server_id)
    )
      return false;
    if (urls.has(row.disconnect_url)) return false;
    urls.add(row.disconnect_url);
    return true;
  });
  const left = open.find((row) => disconnectUnfinished(row));
  if (left) {
    const end = disconnectEndState(left, appName, { requireRetryAuthority });
    return {
      message: end.text,
      variant: "warning",
      pending: true,
      unfinished: true,
      label: end.label,
      retry,
    };
  }
  // Use the console's own words, not the API's gateway_warning. A local
  // removal is not proof that the gateway has stopped using the app.
  const said = gatewaySynced
    ? `Disconnected. Agents can no longer use ${appName}.`
    : `Disconnected in Future AGI. Agents may still have access to ${appName} until the gateway syncs.`;
  const vendor = open.find(vendorPending);
  let more = null;
  if (vendor) {
    more =
      vendor.upstream_revocation === "unconfirmed"
        ? `${appName} did not confirm it removed access; you can remove Future AGI's access in your ${appName} account settings.`
        : `${appName} has not confirmed it removed access yet; you can also remove Future AGI's access in your ${appName} account settings.`;
  }
  return {
    message: more ? `${said} ${more}` : said,
    variant: !gatewaySynced || more ? "info" : "success",
    pending: false,
    unfinished: false,
    label: disconnectEndState(null).label,
    retry,
  };
}

// One result for disconnecting one account in an app's drawer, as for a
// removal: `done`, the drawer's own words, only once the gateway and the
// vendor confirmed. `result` is the disconnect's answer for the account on
// `serverId`, disconnected at `url`; `accounts` are the reader's accounts as
// read again after it ("Your accounts"; none for an account that is not the
// reader's own). Otherwise one warning, with Retry disconnect at `url` while
// the gateway's cleanup is pending, naming the account as `subject` ("Your
// account" when not given).
export function accountDisconnectResult(
  result,
  appName,
  {
    done,
    serverId,
    url,
    accounts = [],
    subject,
    requireRetryAuthority = false,
  } = {},
) {
  const gatewaySynced = result?.gateway_synced === true;
  const answered = {
    server_id: serverId,
    cleanup_pending: result?.cleanup_pending === true || !gatewaySynced,
    upstream_revocation: result?.upstream_revocation ?? null,
    disconnect_url: url || null,
  };
  const read = (Array.isArray(accounts) ? accounts : []).filter(
    (row) => row.server_id === serverId,
  );
  const open = [answered, ...read]
    .filter(unfinished)
    .map((row) =>
      requireRetryAuthority &&
      !serverDisconnectTarget(row.disconnect_url, serverId)
        ? { ...row, disconnect_url: null }
        : row,
    );
  // The same end state as the account's row in "Your accounts" says, decided
  // on that row as read again where it still has a cleanup pending (it knows
  // whether a new sign-in can start), or else on the answer: an answer the
  // gateway did not sync is unfinished, as the row just answered so says.
  const readPending = read.filter((row) => row.cleanup_pending === true);
  const left =
    (readPending.length ? readPending : open).find((row) =>
      disconnectUnfinished(row),
    ) || null;
  if (
    requireRetryAuthority &&
    left &&
    !open.some((row) => row.cleanup_pending && row.disconnect_url)
  ) {
    const end = disconnectEndState({ ...left, disconnect_url: null }, appName, {
      requireRetryAuthority,
    });
    return {
      message: end.text,
      label: end.label,
      variant: "warning",
      pending: true,
      retry: [],
    };
  }
  return (
    pendingResult(open, appName, subject, left) || {
      message: done,
      variant: "success",
      pending: false,
      retry: [],
    }
  );
}

// What the drawer says when a sign-in could not start. The vendor's refusal of
// our client is put in our own words by its code; the vendor's text is never
// shown. Any other refusal keeps the API's own plain message.
export function startFailureText(error, appName, { typedOnly = false } = {}) {
  switch (error?.code) {
    case "oauth_client_refused":
      return `${appName} is not accepting this sign-in right now. Try again in a few minutes; if it keeps happening, ask an admin to check ${appName} in OAuth app setup.`;
    case "org_oauth_app_refused":
      return `${appName} no longer recognises your organization's OAuth app. Check its client ID and secret in OAuth app setup.`;
    case "registration_host_changed":
      return `Ask an admin to set up ${appName} sign-in again`;
    case "another_vendors_sign_in":
      return `${appName} sends people to another vendor to sign in. Ask an admin to set up your organization's own OAuth app for it.`;
    case "app_registration_off":
      return `This deployment no longer lets vendors register Future AGI by themselves. Ask an admin to set up your organization's own OAuth app for ${appName}.`;
    case "callback_needs_https":
      return `Nobody can sign in to ${appName} until this deployment has an https address. Ask whoever runs it.`;
    case "redirect_not_accepted":
      return `${appName} doesn't send people back to this deployment's address, so a sign-in can't finish. Ask whoever runs this deployment to give it a public https address.`;
    case "oauth_client_unavailable":
      return `${appName} doesn't accept Future AGI's own app. Ask an admin to set up your organization's own OAuth app.`;
    case "vendor_busy":
      return `${appName} isn't answering right now. Try again in a few minutes.`;
    case "mcp_off":
      if (typedOnly) return "Connectors are off for this organization.";
      break;
    case "server_disabled":
      if (typedOnly)
        return "An admin has to turn this connector on before you can sign in.";
      break;
    case "per_user_channel_off":
      if (typedOnly)
        return "Your organization can't use personal sign-ins on this deployment. Ask an admin to check the gateway setup.";
      break;
    case "cleanup_pending":
      if (typedOnly)
        return "Wait for the previous disconnect to finish before signing in again.";
      break;
    default:
      break;
  }
  if (typedOnly) return "Sign-in couldn't start. Try again.";
  return error?.message || "Sign-in could not start.";
}

// The account the drawer names as signed in, or null: this user's own active
// account, or for an app with one shared account the organization's, by the
// label the API gives it in the server's `accounts`.
function signedInAccount(server) {
  const accounts = Array.isArray(server?.accounts) ? server.accounts : [];
  const shared = server?.credential_mode === "shared";
  return (
    accounts.find(
      (account) =>
        account?.status === "active" &&
        (shared ? account.scope === "shared" : account.mine === true) &&
        typeof account.label === "string" &&
        account.label.trim() !== "",
    ) || null
  );
}

// The one sign-in state an app's drawer shows, so it never offers a sign-in
// beside "signed in", nor two of them. `target` is where this user starts a
// sign-in from the drawer itself (connect-flow.js), or null.
// - signed_in: the app is connected for this user; `text` says so, naming
//   the account where the API gives one. No sign-in is offered: Try a tool
//   is the main action.
// - sign_in: not signed in (after a decline too), and the drawer has a
//   sign-in: one `label` button in the drawer, none in the OAuth setup.
// - setup: not signed in, and the drawer has no sign-in of its own; the
//   OAuth setup offers one where it is configured and this user may.
// - none: the app does not sign in.
export const signInActionLabel = (appName) => `Sign in to ${appName}`;

export function signInBlock({ appName, status, server, provider, target }) {
  if (!isSignInServer(server, provider)) return { state: "none" };
  if (status === APP_STATUS.CONNECTED) {
    const account = signedInAccount(server);
    const shared = server?.credential_mode === "shared";
    if (account) {
      return {
        state: "signed_in",
        text: shared
          ? `Signed in as ${account.label}, the organization's account.`
          : `Signed in as ${account.label}.`,
      };
    }
    return {
      state: "signed_in",
      text: shared
        ? `Signed in to the organization's ${appName} account.`
        : `Signed in to ${appName}.`,
    };
  }
  if (target) return { state: "sign_in", label: signInActionLabel(appName) };
  return { state: "setup" };
}

// The servers of apps disconnected in an app's drawer during this visit,
// kept in the query client for the whole visit. The drawer said the outcome
// once, the vendor's part too, so "Your accounts" does not list their
// accounts again once nothing is left to do on them here. The app's client
// drops unused data after a minute, so this entry opts out of that window,
// and the lists that read it subscribe to it.
const SAID_AT_DISCONNECT_KEY = ["gateway-mcp-accounts-said-at-disconnect"];
const NONE_SAID = [];

const disconnectVisitKey = (scope) =>
  scope?.orgId == null
    ? SAID_AT_DISCONNECT_KEY
    : [
        ...SAID_AT_DISCONNECT_KEY,
        scope.orgId,
        ...(scope.viewerId ? [scope.viewerId] : []),
      ];

function saidAtDisconnect(queryClient, scope) {
  return queryClient?.getQueryData(disconnectVisitKey(scope)) || NONE_SAID;
}

export function markSaidAtDisconnect(queryClient, serverIds, scope) {
  queryClient.setQueryDefaults(SAID_AT_DISCONNECT_KEY, {
    gcTime: Infinity,
    staleTime: Infinity,
  });
  const said = saidAtDisconnect(queryClient, scope);
  queryClient.setQueryData(disconnectVisitKey(scope), [
    ...new Set([...said, ...(serverIds || []).filter(Boolean)]),
  ]);
}

// An unfinished disconnect (disconnectEndState) never leaves the list: its
// row is where Retry disconnect stays once the drawer closes.
function leftList(row, said) {
  if (ownCleanupState(row)) return false;
  if (isSettledAccount(row)) return true;
  return (
    said.includes(row.server_id) &&
    row.status === "revoked" &&
    row.connected !== true &&
    !disconnectUnfinished(row) &&
    !row.start_url &&
    !row.disconnect_url
  );
}

// Whether an account has left "Your accounts": settled, or on a server whose
// app was disconnected in this visit, with nothing left to do on it here
// (not connected, no cleanup to retry, no sign-in to start).
export function accountLeftList(row, queryClient, scope) {
  return leftList(row, saidAtDisconnect(queryClient, scope));
}

// accountLeftList for a list on screen, which redraws when a drawer marks
// another disconnect. Works without a query client (the account is then
// listed unless it is settled).
export function useAccountLeftList(scope) {
  const queryClient = useContext(QueryClientContext);
  const subscribe = useCallback(
    (onChange) =>
      queryClient
        ? queryClient.getQueryCache().subscribe((event) => {
            if (event?.query?.queryKey?.[0] === SAID_AT_DISCONNECT_KEY[0])
              onChange();
          })
        : () => {},
    [queryClient],
  );
  const said = useSyncExternalStore(subscribe, () =>
    saidAtDisconnect(queryClient, scope),
  );
  return useCallback((row) => leftList(row, said), [said]);
}
