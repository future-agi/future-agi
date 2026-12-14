import { connectTarget, serverDisconnectTarget } from "../connect-flow";

// Vendor confirmation is independent of the gateway eviction barrier. `name`
// is the app's name; without one the notice says "The vendor". `subject` is
// the account disconnected ("Your account" unless an Owner or Admin
// disconnected someone else's or the organization's).
//
// Each notice says, in plain words, what the person can and cannot do now
// and the one next step: once the gateway dropped the account's access,
// agents can no longer use the app with it; until then they may still
// (stillInUseText); while Future AGI could not finish removing it
// (`pending`), Retry disconnect finishes it; when the vendor did not
// confirm, where to remove access.
function ownAccount(subject) {
  return !subject || subject === "Your account";
}

function noLongerUsed(name, subject) {
  const app = name || "this app";
  const account = ownAccount(subject)
    ? "your account"
    : subject.replace(/^The /, "the ");
  return `Agents can no longer use ${app} with ${account}.`;
}

function finishWithRetry(subject) {
  return ownAccount(subject)
    ? "Future AGI could not finish removing it yet; use Retry disconnect before you connect again."
    : "Future AGI could not finish removing it yet; use Retry disconnect.";
}

// The one sentence for an account Future AGI has not finished removing
// while the gateway may still hold its access (it does until the gateway
// drops it, at most until that access expires): its row, the drawer and a
// toast say it alike. Only the reader's own is told it can connect again.
export function stillInUseText(name, subject = "Your account") {
  const app = name || "this app";
  const own = ownAccount(subject);
  const lead = own ? `Your account on ${app}` : subject;
  const next = own
    ? "use Retry disconnect, then you can connect again"
    : "use Retry disconnect";
  return `${lead} is not fully disconnected yet: agents may still use it until Future AGI finishes removing it; ${next}.`;
}

// The confirm before an account is disconnected, in an app's drawer and in
// "Your accounts" alike.
export function disconnectConfirmText(name) {
  const app = name || "this app";
  return `Agents stop using ${app} with this account once Future AGI finishes removing it; you can also remove Future AGI's access in your ${app} account settings.`;
}

// `gateway`: whether the gateway may still hold the account's access. A
// pending cleanup whose vendor is not the one left to answer is the
// gateway's (the API holds a new sign-in only for that); a disconnect's
// answer says so itself (gateway_synced, disconnectNotice).
export function cleanupNotice(
  revocation,
  pending,
  name,
  subject = "Your account",
  gateway = revocation !== "pending",
) {
  const who = name || "The vendor";
  const lead = noLongerUsed(name, subject);
  const vendor = `${who} did not confirm that it removed access. You can also remove Future AGI's access in your ${name || "vendor"} account settings.`;
  const unsupported = `${who} does not support revoking access from here. Remove access in your ${name || "vendor"} account settings.`;
  if (pending && gateway) {
    const still = stillInUseText(name, subject);
    if (revocation === "unconfirmed") return `${still} ${vendor}`;
    if (revocation === "revocation_not_supported")
      return `${still} ${unsupported}`;
    return still;
  }
  if (revocation === "unconfirmed") {
    return pending ? `${lead} ${vendor} ${finishWithRetry(subject)}` : vendor;
  }
  if (revocation === "revocation_not_supported") {
    return pending
      ? `${lead} ${unsupported} ${finishWithRetry(subject)}`
      : unsupported;
  }
  if (revocation === "pending") {
    return pending
      ? `${lead} ${who} has not confirmed that it removed access yet, and Future AGI could not finish removing it; use Retry disconnect.`
      : `${who} has not confirmed that it removed access yet. Nothing else is needed; Future AGI asks again if you connect again.`;
  }
  return pending ? `${lead} ${finishWithRetry(subject)}` : null;
}

export function disconnectNotice(id, result, name) {
  const label = name || id;
  // An answer the gateway did not sync is not finished either.
  const notice = cleanupNotice(
    result.upstream_revocation,
    result.cleanup_pending === true || result.gateway_synced !== true,
    label,
    "Your account",
    result.gateway_synced !== true,
  );
  if (notice) return { message: notice, variant: "warning" };
  return {
    message: `Your account on ${label} is disconnected.`,
    variant: "success",
  };
}

// The same outcome as disconnectNotice, in one short sentence, for a toast
// said where no row of "Your accounts" shows the detail.
export function disconnectToast(id, result, name) {
  const label = name || id;
  const who = name || "the vendor";
  if (result.gateway_synced !== true) return stillInUseText(label);
  // Only the vendor is left to answer: the gateway dropped the access.
  if (result.cleanup_pending === true) {
    return `Agents can no longer use ${label} with your account, but Future AGI could not finish removing it; use Retry disconnect.`;
  }
  if (result.upstream_revocation === "unconfirmed") {
    return `Your account on ${label} is disconnected; ${who} did not confirm it removed access.`;
  }
  if (result.upstream_revocation === "revocation_not_supported") {
    return `Your account on ${label} is disconnected; ${who} does not support revoking access from here.`;
  }
  if (result.upstream_revocation === "pending") {
    return `Your account on ${label} is disconnected; ${who} has not confirmed yet.`;
  }
  return `Your account on ${label} is disconnected.`;
}

// An account that is over: disconnected, with no sign-in to start, nothing to
// disconnect or retry, and no vendor refusal to report (a vendor that has not
// answered yet needs nothing from the person). It leaves
// "Your accounts" instead of standing there as a finished row.
export function isSettledAccount(connection) {
  return (
    connection.status === "revoked" &&
    connection.connected !== true &&
    connection.cleanup_pending !== true &&
    !connection.start_url &&
    !connection.disconnect_url &&
    connection.upstream_revocation !== "unconfirmed" &&
    connection.upstream_revocation !== "revocation_not_supported"
  );
}

// The one end state of a disconnect, decided here for an app's drawer and
// for "Your accounts" alike, from the account's row as last read (and, for
// a disconnect just answered on that row, `incomplete`: its answer said the
// gateway's cleanup is not confirmed):
// - unfinished: the account's cleanup is still pending. Both say so in the
//   same words (`label`, `text`), with Retry disconnect as the one action;
//   Connect again is held until it finishes, as the API refuses a new
//   sign-in meanwhile. The one exception is an account whose vendor alone
//   has not confirmed while a new sign-in can start here: it keeps its
//   words, but its one action is still Retry disconnect until it finishes.
// - settled: nothing is pending; the drawer reads Not connected with
//   Connect again, and the account leaves "Your accounts".
export const UNFINISHED_LABEL = "Disconnect not finished";
export const SETTLED_LABEL = "Not connected";
export const RETRY_DISCONNECT = "Retry disconnect";
export const CONNECT_AGAIN = "Connect again";

export function disconnectUnfinished(row, { incomplete = false } = {}) {
  if (!row || (row.cleanup_pending !== true && !incomplete)) return false;
  const startable =
    row.start?.state === "ready" && Boolean(connectTarget(row.start_url));
  return !(row.upstream_revocation === "pending" && startable);
}

// The words of an unfinished disconnect, naming the vendor while its
// confirmation is open, otherwise saying agents may still use the account
// (stillInUseText). `subject` names the account when it is not the reader's own
// (an Owner or Admin disconnecting the organization's or a member's); only
// the reader's own is told it can connect again.
export function unfinishedText(name, revocation, subject = "Your account") {
  if (revocation !== "unconfirmed" && revocation !== "pending") {
    return stillInUseText(name, subject);
  }
  const app = name || "this app";
  const who = name || "the vendor";
  const own = !subject || subject === "Your account";
  const why =
    revocation === "unconfirmed"
      ? `${who} did not confirm that it removed access`
      : `${who} has not confirmed that it removed access yet`;
  const settings =
    revocation === "unconfirmed"
      ? ` You can also remove Future AGI's access in your ${name || "vendor"} account settings.`
      : "";
  const lead = own ? `Your account on ${app}` : subject;
  const next = own
    ? "Use Retry disconnect to finish it; you can connect again once it is done."
    : "Use Retry disconnect to finish it.";
  return `${lead} is not fully disconnected yet: ${why}. ${next}${settings}`;
}

export function disconnectEndState(row, name, options) {
  if (disconnectUnfinished(row, options)) {
    if (
      options?.requireRetryAuthority &&
      !serverDisconnectTarget(
        row.disconnect_url,
        row.server_id,
        options.apiBase,
      )
    ) {
      return {
        unfinished: true,
        label: UNFINISHED_LABEL,
        text: `Agents may still use ${name || "this app"} until Future AGI finishes removing the account. Check again to see whether removal has finished.`,
        action: "Check again",
      };
    }
    return {
      unfinished: true,
      label: UNFINISHED_LABEL,
      text: unfinishedText(name, row.upstream_revocation),
      action: RETRY_DISCONNECT,
    };
  }
  return {
    unfinished: false,
    label: SETTLED_LABEL,
    text: null,
    action: CONNECT_AGAIN,
  };
}

// The own account and shared account have the same path; the mode must
// also agree with the reviewed personal action.
export function ownDisconnectTarget(url, serverId) {
  const target = serverDisconnectTarget(url, serverId);
  if (!target) return null;
  const modes = new URL(target).searchParams.getAll("mode");
  return modes.length === 0 || (modes.length === 1 && modes[0] === "user")
    ? target
    : null;
}

export const OWN_DISCONNECT_SCOPE =
  "This removes your saved gateway sign-in. It does not remove the organization's setup or anyone else's sign-in.";
export const OWN_DISCONNECT_UNKNOWN =
  "Future AGI hasn't confirmed that the disconnect finished.";

export function gatewayCleanupWarning(appName) {
  return appName
    ? `Agents may still have access to ${appName} until the gateway confirms the change.`
    : "Agents may still have access until the gateway confirms the change.";
}

export function vendorCleanupWarning(outcome, vendorName) {
  if (outcome === "revocation_not_supported") {
    return `${vendorName || "The vendor"} does not support revoking access from here. Remove access in your ${vendorName || "vendor"} account settings.`;
  }
  if (outcome !== "pending" && outcome !== "unconfirmed") return null;
  return `${vendorName || "The vendor"} has not confirmed that it removed Future AGI's access. You can check access in your ${vendorName || "vendor"} account settings.`;
}

// Classify only the current reader's cleanup, independently of an org push.
// An available start URL does not establish that a particular cleanup finished.
export function ownCleanupConfirmed(row) {
  return (
    row?.start?.reason !== "cleanup_pending" &&
    (row?.gateway_synced === true ||
      (row?.status === "revoked" &&
        row.cleanup_pending === false &&
        row.upstream_revocation === "confirmed"))
  );
}

export function ownCleanupState(row, response) {
  if (row?.start?.reason === "cleanup_pending" || row?.gateway_synced === false)
    return "gateway";
  if (ownCleanupConfirmed(row)) return null;
  if (response?.gateway_synced === false) return "gateway";
  if (row?.cleanup_pending === true && response?.gateway_synced !== true)
    return "unknown";
  if (response && response.gateway_synced !== true) return "unknown";
  return null;
}

// An outcome is about the grant that requested removal, not a newer sign-in.
export function currentOwnRemoval(row, outcome) {
  if (
    row?.status === "active" &&
    row.connected_at &&
    row.connected_at !== outcome?.connectedAt
  ) {
    return null;
  }
  return outcome;
}
