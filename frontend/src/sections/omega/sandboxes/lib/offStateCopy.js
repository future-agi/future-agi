import {
  customerCopy,
  isCustomerSafe,
} from "src/sections/omega/shared/omegaReasons";
import {
  defaultMessage,
  OMEGA_STATE,
  stateForStatus,
} from "src/sections/omega/shared/omegaStates";

import {
  DEPLOYMENT_ADMIN,
  DEPLOYMENT_ADMIN_WHO,
  WORKSPACE_ADMIN,
  workspaceAdminWho,
} from "./recipients";

export const OFF_TITLE = "Sandboxes are off on this deployment";
export const OFF_REASON_TITLE = "Sandboxes are unavailable on this deployment";
export const OFF_OLDER_SERVER_TITLE = "Sandboxes service is unavailable";

export const OFF_LINE_ADMIN = "No sandbox host is connected.";
export function offMemberLine(workspaceName) {
  return `Agents can't run code in sandboxes. Ask ${WORKSPACE_ADMIN} (${workspaceAdminWho(workspaceName)}) to get Sandboxes working.`;
}
export const OFF_LINE_MEMBER = offMemberLine();

export const OFF_HOST_ADMIN_NEXT = `Ask ${DEPLOYMENT_ADMIN} (${DEPLOYMENT_ADMIN_WHO}) to connect a sandbox host. If that's you, use the setup guide.`;
export const HOST_HELP =
  "A sandbox host is a machine that gives agents an isolated place to run code.";
export const DOCS_RETURN_HINT =
  "The setup guide opened in a new tab. Come back here and press Check again when the host is connected.";

export function offReasonNext({
  canEdit = false,
  canCheck = false,
  workspaceName,
} = {}) {
  if (!canEdit) {
    return `Ask ${WORKSPACE_ADMIN} (${workspaceAdminWho(workspaceName)}) to check with the team that runs Future AGI.`;
  }
  return `Give the details to ${DEPLOYMENT_ADMIN} (${DEPLOYMENT_ADMIN_WHO}). If that's you, review the reason above${canCheck ? " before checking again" : ""}.`;
}

// The shape is kept for callers that render Updates as an inline link.
export const OFF_OLDER_SERVER = {
  before:
    "The Sandboxes service answered 503 Service unavailable without giving a cause. Open ",
  link: "Updates",
  after: " to compare versions.",
};

const workspaceText = (name) =>
  name ? `our ${name} workspace` : "our Future AGI workspace";

const messageKey = (value) =>
  typeof value === "string"
    ? value.trim().replace(/\.$/, "").toLowerCase()
    : "";
const messageAllowlist = (messages) =>
  new Map(messages.map((message) => [messageKey(message), message]));

// Match whole messages and return our own text, never the server's prose.
// Display-friendly text is not necessarily safe to share verbatim.
const UPGRADE_OFF_REASON =
  "Sandboxes are turned off on this deployment during an upgrade.";
const WITHHELD_OFF_REASON =
  "Sandboxes are withheld on this deployment (product_withheld). Declare hosted_sandboxes in OMEGA_RELEASED_PARTS to enable Sandboxes.";
const REMOTE_ONLY_OFF_REASON =
  "This deployment runs sandboxes on a dedicated sandbox machine only and has no local container engine configured.";
const SHAREABLE_OFF_REASONS = messageAllowlist([
  "Sandboxes are paused during an upgrade.",
  "Sandboxes are paused for maintenance.",
  "Sandboxes are paused for this region.",
  UPGRADE_OFF_REASON,
  "Your plan includes no sandboxes.",
  "Sandboxes need the artifact store and the accounts plane; this deployment has neither wired.",
  "Sandboxes are withheld on this deployment (product_withheld).",
  WITHHELD_OFF_REASON,
  REMOTE_ONLY_OFF_REASON,
  "Sandboxes are turned off in this deployment's configuration (OMEGA_WORKSPACE_SANDBOXES is off).",
  "No container sandbox runtime is bound on this deployment (OMEGA_CONTAINER_SANDBOX=1).",
  "This deployment's sandbox host is not ready yet.",
  "Sandboxes need account services, and none are wired on this deployment.",
]);
SHAREABLE_OFF_REASONS.set(messageKey("product_withheld"), WITHHELD_OFF_REASON);
SHAREABLE_OFF_REASONS.set(messageKey("remote_only"), REMOTE_ONLY_OFF_REASON);
// EE's machine-readable cause for the same refusal (createRefusal.cause).
SHAREABLE_OFF_REASONS.set(
  messageKey("sandbox_machine_required"),
  REMOTE_ONLY_OFF_REASON,
);
SHAREABLE_OFF_REASONS.set(
  messageKey(
    "Sandboxes are not available on this deployment: it runs sandboxes on its sandbox machine only, and builds no local container engine.",
  ),
  REMOTE_ONLY_OFF_REASON,
);
const STOCK_503_MESSAGES = messageAllowlist([
  "Service unavailable.",
  "503 Service unavailable.",
  "Sandboxes aren't available on this deployment.",
  "Sandboxes are unavailable on this deployment.",
  "Sandboxes are not available on this deployment.",
  "Sandboxes are not enabled on this deployment.",
  "Sandboxes aren't available right now.",
]);

export function shareableOffReason(value) {
  return SHAREABLE_OFF_REASONS.get(messageKey(value)) ?? null;
}

export function offReasonForMember(description) {
  return shareableOffReason(description) === UPGRADE_OFF_REASON
    ? "Sandboxes are paused during an upgrade."
    : description;
}

const safe503Message = (message) =>
  STOCK_503_MESSAGES.get(messageKey(message)) ?? shareableOffReason(message);

/** A member's request to their workspace admin. */
export function offRequestText(
  workspaceName,
  { hasReason = false, reason } = {},
) {
  const workspace = workspaceText(workspaceName);
  if (!hasReason) {
    return `Could you ask the deployment admin to connect a sandbox host for ${workspace}? No host is connected, so agents can't run code in sandboxes.`;
  }
  const detail = shareableOffReason(reason);
  return `Could you check why sandboxes aren't available for ${workspace}? ${detail || "Agents can't run code in sandboxes right now."}`;
}

/** An admin's handoff to the deployment admin. */
export function offDetailsText(workspaceName, reason) {
  const detail = shareableOffReason(reason);
  return `Sandboxes aren't available for ${workspaceText(workspaceName)}.${detail ? ` The deployment gave this reason: "${detail}"` : ""} Could you check what needs to change so agents can run code in sandboxes again?`;
}

function checkDate(value) {
  if (value == null) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatCheckTime(date, { timeZone } = {}) {
  const checkedAt = checkDate(date);
  if (!checkedAt) return null;
  return new Intl.DateTimeFormat(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
    timeZone,
    timeZoneName: "short",
  }).format(checkedAt);
}

/** Date and wall-clock time, in the same zone even around midnight. */
export function formatCheckedAt(date, options) {
  const checkedAt = checkDate(date);
  if (!checkedAt) return null;
  const day = new Intl.DateTimeFormat(undefined, {
    day: "numeric",
    month: "short",
    year: "numeric",
    timeZone: options?.timeZone,
  }).format(checkedAt);
  return `${day} at ${formatCheckTime(checkedAt, options)}`;
}

function statusText(status) {
  if (!Number.isInteger(status) || status < 100 || status > 599) return null;
  return status === 503 ? "503 Service unavailable" : `HTTP ${status}`;
}

const CHECK_HOST_CAUSES = new Map([
  [
    "sandbox_host_unreachable",
    "The sandbox service couldn't reach the sandbox host.",
  ],
  ["sandbox_host_failed", "The sandbox host didn't respond successfully."],
  [
    "sandbox_host_refused",
    "The sandbox host rejected the sandbox service's request.",
  ],
]);

function sessionCheckFailure(result, next = "Try again in a moment.") {
  return {
    attempt: "Tried to start an Omega session",
    cause: `The Omega session exchange ${result}, so the sandbox check couldn’t start.`,
    next,
  };
}

/** A failed Sandboxes read: use structured evidence, not the error's prose. */
export function checkFailureCause(error, { inSettings = false } = {}) {
  const { status, code, name, reason, retryAfter, state } = error ?? {};
  const http = statusText(status) ? `HTTP ${status}` : null;
  const httpSuffix = http ? ` (${http})` : "";
  const retry = "Try again in a moment.";
  const reconnect = "Check your connection, then try again.";

  // The assertion minter uses the signed-out state for a 401. A gateway
  // 401 instead uses the refused state, so it isn't evidence of an ended session.
  if (state === OMEGA_STATE.SIGNED_OUT) {
    return sessionCheckFailure(
      `couldn’t continue because your Future AGI session ended${httpSuffix}`,
      "Sign in again.",
    );
  }

  if (state === OMEGA_STATE.REAUTH) {
    return {
      attempt: "Tried to start an Omega session",
      cause:
        "Future AGI needs a recent check that it’s you, so the sandbox check couldn’t start.",
      next: "Confirm it’s you or sign in again, then try again.",
    };
  }

  // These errors come from the assertion minter, before the sandbox read.
  switch (code) {
    case "session_exchange_unavailable":
      return sessionCheckFailure(
        http ? `returned ${http}` : "didn’t get a response",
        http ? retry : reconnect,
      );
    case "session_exchange_throttled": {
      const wait =
        Number.isFinite(retryAfter) && retryAfter > 0
          ? `${retryAfter} ${retryAfter === 1 ? "second" : "seconds"}`
          : "a few seconds";
      return sessionCheckFailure(
        `received too many requests${httpSuffix}`,
        `Wait ${wait}, then try again.`,
      );
    }
    case "session_exchange_refused":
      return sessionCheckFailure(
        `refused access${httpSuffix}`,
        `Ask ${WORKSPACE_ADMIN} to check your Omega access.`,
      );
    case "omega_viewer_not_admitted":
      return sessionCheckFailure(
        `refused viewer access${httpSuffix}`,
        `Ask ${WORKSPACE_ADMIN} for member access.`,
      );
    case "invalid_session_exchange_response":
      return sessionCheckFailure("didn’t return a usable session");
    default:
      break;
  }

  const component = inSettings ? "Sandbox settings" : "the sandbox service";
  const attempt = inSettings ? "Tried to read Sandbox settings" : undefined;
  if (status === 504 || code === "omega_remote_timeout") {
    const subject = inSettings ? component : "The sandbox service";
    return {
      attempt,
      cause: `${subject} took too long to answer${httpSuffix}.`,
      next: retry,
    };
  }
  if (!http && (name === "TimeoutError" || state === "timeout")) {
    return {
      attempt,
      cause: `The check timed out before ${component} answered.`,
      next: retry,
    };
  }
  if (
    !http &&
    (code === "network_error" ||
      state === "network" ||
      state === "offline" ||
      error instanceof TypeError)
  ) {
    return {
      attempt,
      cause: inSettings
        ? "Your browser couldn't reach the server to read Sandbox settings."
        : "Your browser couldn't reach the server, so nothing was checked.",
      next: reconnect,
    };
  }
  const answer = http
    ? `${inSettings ? component : "The service"} returned ${http}.`
    : "The check didn't complete.";
  const cause = CHECK_HOST_CAUSES.get(reason) ?? "The cause is unknown.";
  return {
    attempt,
    cause: `${answer} ${cause}`,
    next: `Ask ${DEPLOYMENT_ADMIN} to check ${component}.`,
  };
}

/** Only the app's page category; no origin, user-supplied path parts, or IDs. */
function appPage(page) {
  if (!page) return null;
  try {
    const { pathname } = new URL(page, "https://app.invalid");
    if (
      pathname === "/dashboard/settings/sandboxes" ||
      pathname === "/dashboard/settings/sandboxes/"
    ) {
      return "/dashboard/settings/sandboxes";
    }
    if (/^\/dashboard\/sandboxes(?:\/|$)/.test(pathname))
      return "/dashboard/sandboxes";
  } catch {
    // A malformed path doesn't provide a page we can name.
  }
  return null;
}

/** The same facts appear on-screen and in the copied handoff. */
export function olderServerDiagnostic({
  workspaceName,
  status,
  code,
  message,
  hasMessage,
  checkedAt,
  version,
} = {}) {
  const answer = statusText(status);
  const safeCode = /^[a-z][a-z_]{0,47}$/.test(code ?? "") ? code : null;
  const safeVersion =
    /^v?\d{1,5}(?:\.\d{1,5}){1,3}(?:[-+][a-z0-9.-]{1,24})?$/i.test(
      version ?? "",
    )
      ? version
      : null;
  return [
    {
      label: "What was checked",
      value: `Sandboxes service for ${workspaceName ? `workspace ${workspaceName}` : "this workspace"}`,
    },
    {
      label: "Answer",
      value: answer ? "The service responded." : "No HTTP status was reported.",
    },
    {
      label: "Status",
      value:
        [answer, safeCode && (answer ? `(${safeCode})` : safeCode)]
          .filter(Boolean)
          .join(" ") || "Not reported by the server",
    },
    {
      label: "Server message",
      value:
        safe503Message(message) ||
        (hasMessage || message
          ? "Not available to share"
          : "Not reported by the server"),
    },
    {
      label: "Checked at",
      value: formatCheckedAt(checkedAt, { timeZone: "UTC" }) || "Not recorded",
    },
    { label: "Version", value: safeVersion || "Not reported by the server" },
  ];
}

export function olderServerDetailsText({ checkedAt, page, ...facts } = {}) {
  const checkedIso = checkDate(checkedAt)?.toISOString();
  const lines = olderServerDiagnostic({ ...facts, checkedAt }).map(
    ({ label, value }) =>
      `${label}: ${value}${label === "Checked at" && checkedIso ? ` (${checkedIso})` : ""}`,
  );
  const path = appPage(page);
  if (path) lines.push(`App page: ${path}`);
  return lines.join("\n");
}

export function offCheckResult({
  cause,
  canEdit = false,
  canOpenUpdates = false,
  at,
  status,
  reason,
  failure,
  page,
  timeZone,
} = {}) {
  const completed = formatCheckedAt(at, { timeZone });
  const inSettings = appPage(page) === "/dashboard/settings/sandboxes";
  const timed = (action) => `${action}${completed ? ` on ${completed}` : ""}.`;
  if (failure) {
    const {
      attempt = "Tried to check the sandbox service",
      cause: why,
      next,
    } = checkFailureCause(failure, { inSettings });
    return {
      title: "Couldn't confirm availability",
      checked: timed(attempt),
      cause: why,
      next,
    };
  }
  const askWorkspace = `Ask ${WORKSPACE_ADMIN} to look into it.`;
  const checked = (what) =>
    timed(`Checked ${inSettings ? "Sandbox settings" : what}`);
  if (cause === "noHost") {
    return {
      title: "Still no sandbox host",
      checked: checked("the deployment's sandbox setup"),
      cause: "The deployment answered that no sandbox host is connected.",
      next: canEdit
        ? "Finish connecting the host, then check again."
        : `Ask ${WORKSPACE_ADMIN} to help get a host connected.`,
    };
  }
  if (cause === "reason") {
    // The on-screen result can repeat the display-safe cause from the page;
    // clipboard text is filtered separately through shareableOffReason. Our
    // own allowlisted cause (product_withheld names the setting to declare)
    // is shown as the page shows it.
    const detail =
      shareableOffReason(reason) || (isCustomerSafe(reason) ? reason : null);
    return {
      title: "Sandboxes are still unavailable",
      checked: checked("whether Sandboxes can run"),
      cause: detail
        ? `The deployment gave this reason: ${detail}`
        : "The deployment still reports that Sandboxes can't run.",
      next: canEdit
        ? `Share the reason with ${DEPLOYMENT_ADMIN}.`
        : askWorkspace,
    };
  }
  const answer = statusText(status);
  return {
    title: "Sandboxes are still unavailable",
    checked: checked("the Sandboxes service"),
    cause: answer
      ? `The service answered ${answer}. It did not say why.`
      : "The service did not report why Sandboxes are unavailable.",
    next: canOpenUpdates
      ? "Open Updates to compare versions."
      : canEdit
        ? `Share the diagnostic with ${DEPLOYMENT_ADMIN}.`
        : askWorkspace,
  };
}

export const OFF_SERVICE_ANSWER =
  "The Sandboxes service answered 503 Service unavailable but did not say why.";

export function offServiceRequestText(workspaceName) {
  return `Could you check why Sandboxes aren't available for ${workspaceText(workspaceName)}? ${OFF_SERVICE_ANSWER}`;
}

export function offHostRequestText(workspaceName) {
  return `Could you connect a sandbox host for ${workspaceText(workspaceName)}? No host is connected, so agents can't run code in sandboxes.`;
}

/** Keep presence separately from the allowlisted words that may be shared. */
export function sandboxMessageFacts(message) {
  return {
    message: safe503Message(message) ?? null,
    hasMessage: Boolean(messageKey(message)),
  };
}

function messageFactsFromErrorCopy(error) {
  // Some callers supply an error without wire metadata. The client fallback
  // alone is not evidence of a server message in those cases.
  const state = error.state ?? stateForStatus(error.status);
  const fallback = customerCopy({
    status: error.status,
    code: error.code,
    reason: error.reason,
    fallbackState: state,
  }).message;
  const key = messageKey(error.message);
  return sandboxMessageFacts(
    key === messageKey(fallback) || key === messageKey(defaultMessage(state))
      ? null
      : error.message,
  );
}

/** Only structured facts, never the raw response or detail object. */
export function sandboxServiceFacts(error, checkedAt) {
  if (error?.status !== 503) return null;
  return {
    status: error.status,
    code: error.code,
    ...(error.sandboxMessage ?? messageFactsFromErrorCopy(error)),
    version: typeof error.version === "string" ? error.version : null,
    checkedAt: checkedAt || null,
  };
}
