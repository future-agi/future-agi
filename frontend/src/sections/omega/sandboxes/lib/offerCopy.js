import { SIGN_IN_EXPIRED_TITLE } from "../../shared/signInProbe";
import { formatCheckedAt } from "./offStateCopy";
import {
  DEPLOYMENT_ADMIN,
  DEPLOYMENT_ADMIN_WHO,
  WORKSPACE_ADMIN,
  workspaceAdminWho,
} from "./recipients";
import { limitReached } from "./runningLimit";

/**
 * Future AGI's words for why a template, or any create at all, is not offered.
 *
 * EE's reasons are written for whoever runs the deployment: a template whose
 * image is missing says "not on the container host yet. An operator builds it
 * with deploy/sandbox-images/build.mjs", and a refused create ends with "An
 * operator can offer ...". Keep confirmed causes in plain language without
 * publishing instructions meant only for the person who runs the deployment.
 */

/**
 * Why a size or template the person who runs the deployment has turned off
 * can't be picked. A refusal that names only such items says so in its title
 * instead, since nothing in Sandbox settings can turn them on.
 */
export const OPERATOR_REASON = "Not offered on this deployment.";

const TEMPLATE_REASONS = {
  operator: OPERATOR_REASON,
  workspace:
    "Not offered in this workspace. A workspace admin can turn it on in Settings.",
};

// Sentences written for the people who run the deployment, not for customers,
// and "not ... yet" promises (nothing on a customer screen reads as unfinished).
const OPERATOR_WORDS =
  /\b(operator|operators|provider|providers|binding|colima|yet)\b|container host|\.mjs\b|\bdeploy[/]/i;
const TEMPLATE_IMAGE_MISSING =
  /^This template's image is not on the container host(?: yet)?\.?$/i;
// Recognize the measurements, not an arbitrary sentence containing the host.
// The host-first form can use a semicolon between its two capacity facts;
// anything appended after the measurement clause isn't part of the finding.
const QUANTITY = String.raw`\d+(?:\.\d+)?(?: (?:[KMGT]i?B(?: of (?:memory|RAM))?|v?CPUs?|cores?))?`;
const MEASURED_HOST_FINDING = new RegExp(
  `^(This size needs ${QUANTITY}, but (?:the container host (?:only )?has ${QUANTITY}|(?:only )?${QUANTITY} (?:is|are) available on the container host)|The container host (?:only )?has ${QUANTITY}(?:; this size needs ${QUANTITY})?)(?=[.!?]?$|\\s*[;:])`,
  "i",
);
// Keep the existing host-first compatibility phrasing, not mid-sentence
// mentions that can occur in deployment instructions or diagnostics.
const HOST_COMPATIBILITY =
  /^The container host (?=(?:is|supports|doesn't support|does not support|can't|cannot)\b)[^;:]*$/i;

function customerSentence(sentence) {
  if (TEMPLATE_IMAGE_MISSING.test(sentence))
    return "This template's image is missing on this deployment.";
  const capacity = MEASURED_HOST_FINDING.exec(sentence)?.[1];
  if (capacity)
    return `${capacity.replace(/container host/i, "sandbox host")}.`;
  if (HOST_COMPATIBILITY.test(sentence))
    return sentence.replace(/container host/i, "sandbox host");
  return sentence;
}

/** Keep confirmed causes and omit instructions for the deployment admin. */
export function customerSentences(text) {
  if (typeof text !== "string") return "";
  // A sentence ends at . ! or ? followed by a space, so "0.5 CPU" stays whole.
  return text
    .split(/(?<=[.!?])\s+/)
    .map((sentence) => sentence.trim())
    .map(customerSentence)
    .filter((sentence) => sentence && !OPERATOR_WORDS.test(sentence))
    .join(" ");
}

/**
 * What a template card or a form error says when the template has no reason
 * of its own beyond "it can't run here": the card has no title saying so.
 */
export const TEMPLATE_CANT_RUN = "Can't run on this deployment.";

/**
 * Why this template cannot be picked, for the card and the form. For a host
 * refusal, keep the reported cause, or return null if the reason consists
 * only of deployment instructions.
 */
export function templateReason(template) {
  if (!template || template.available) return null;
  if (template.refusedBy === "host")
    return customerSentences(template.reason) || null;
  const known = TEMPLATE_REASONS[template.refusedBy];
  if (known) return known;
  // "size" (EE's own words name the size it needs) and older EEs without
  // `refusedBy`: EE's text, without any sentence meant for the operator.
  return customerSentences(template.reason) || TEMPLATE_REASONS.operator;
}

const SIZE_REASONS = {
  host: "Too big for the machines this deployment runs sandboxes on.",
  operator: OPERATOR_REASON,
  workspace:
    "Not offered in this workspace. A workspace admin can turn it on in Settings.",
};

const CEILING_REASON_RE = /^Above this deployment's sandbox limit\b/i;

function formatLimitCeiling(maxLimits) {
  if (!maxLimits || typeof maxLimits !== "object") return null;
  const cpus = Number(maxLimits.cpus);
  const memoryMb = Number(maxLimits.memoryMb);
  if (
    !Number.isFinite(cpus) ||
    cpus <= 0 ||
    !Number.isFinite(memoryMb) ||
    memoryMb <= 0
  ) {
    return null;
  }
  const cpuLabel = cpus === 1 ? "1 CPU" : `${cpus} CPUs`;
  const memLabel =
    memoryMb >= 1024 && memoryMb % 1024 === 0
      ? `${memoryMb / 1024} GB`
      : `${memoryMb} MiB`;
  return `Above this deployment's sandbox limit (${cpuLabel}, ${memLabel}).`;
}

/**
 * Why this size cannot be picked. EE's "ceiling" reason states this
 * deployment's limit in plain words and stays (or is formatted dynamically
 * from `caps.limits.max` when supplied so the displayed ceiling never
 * contradicts the active deployment cap); its host reason names the
 * "container host", an internal name, so it is worded here.
 */
export function sizeReason(size, maxLimits) {
  if (!size || size.available) return null;
  if (
    maxLimits &&
    (size.refusedBy === "ceiling" ||
      (!size.refusedBy &&
        CEILING_REASON_RE.test(String(size.reason || "").trim())))
  ) {
    const formatted = formatLimitCeiling(maxLimits);
    if (formatted) return formatted;
  }
  return (
    SIZE_REASONS[size.refusedBy] ||
    customerSentences(size.reason) ||
    SIZE_REASONS.operator
  );
}

const REFUSAL_HEADLINES = {
  size: "None of the sizes this workspace offers can run on this deployment.",
  template:
    "None of the templates or images this workspace offers can be used on this deployment.",
};

/**
 * The banner title for a refused size or template when it can't name the
 * items, in the same grammar as a named one ("Large and XL can't run on this
 * deployment"), and only as much as is known. `stored` is the length of the
 * workspace's stored list for that field (null when unknown): exactly 1 is
 * "This size ...", 2 or more is "No offered size ...". With no stored list,
 * "offered" would claim an offer nobody made: when Settings has a size this
 * deployment can run (`canOffer`) the workspace's sizes are the ones that
 * can't, else no size can run here at all.
 */
const REFUSAL_TITLES = {
  size: {
    one: "This size can't run on this deployment",
    offered: "No offered size can run on this deployment",
    workspace: "This workspace's sizes can't run on this deployment",
    none: "No size can run on this deployment",
  },
  template: {
    one: "This template can't run on this deployment",
    offered: "No offered template can run on this deployment",
    workspace: "This workspace's templates can't run on this deployment",
    none: "No template can run on this deployment",
  },
};
export function createRefusalTitle(
  refusal,
  { stored = null, canOffer = false } = {},
) {
  const titles = REFUSAL_TITLES[refusal?.field];
  if (!titles) return null;
  if (stored === 1) return titles.one;
  if (stored > 1) return titles.offered;
  return canOffer ? titles.workspace : titles.none;
}

/** Why New sandbox is off while a refusal is set: EE refuses every create then. */
export const CREATE_BLOCKED_LINE =
  "New sandboxes can't be created until this is fixed.";

const REFUSAL_FALLBACK_TITLE = "These sandbox settings can't be used here";

const FIELD_PLURALS = { size: "sizes", template: "templates" };

function settingsNext({
  field,
  canEdit,
  inSettings,
  runnableNames,
  workspaceName,
}) {
  const place = inSettings ? "below" : "in Sandbox settings";
  const admin = `${WORKSPACE_ADMIN} (${workspaceAdminWho(workspaceName)})`;
  if (!FIELD_PLURALS[field]) {
    return canEdit
      ? `You can change what's offered ${place}.`
      : `Ask ${admin} to change what's offered ${place}.`;
  }
  if (!runnableNames.length) {
    return canEdit
      ? `Offer a ${field} this deployment can run ${place}.`
      : `Ask ${admin} to offer a ${field} this deployment can run ${place}.`;
  }
  const item = runnableNames.length === 1 ? "it" : "one";
  const options = `${joinNames(runnableNames)} can run here.`;
  return canEdit
    ? `${options} Offer ${item} ${place}.`
    : `${options} Ask ${admin} to offer ${item} ${place}.`;
}

/** The Sandbox settings card a refused field leads to. */
const REFUSAL_SECTIONS = { size: "sizes", template: "templates" };

// EE writes its reasons about the workspace's admins in the third person
// ("A workspace owner or admin can offer Small ..."). An admin is that
// person, so those sentences are left out of what an admin reads.
const ABOUT_ADMINS = /\b(admin|admins|owner|owners)\b/i;

/** "A", "A and B", "A, B and C". */
export function joinNames(names) {
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/**
 * The reason line for the items a refusal names: their own reason when they
 * share one, else each item with its reason ("Large: Too big ... XL: Above
 * ..."), so every reason stays with what it is about.
 */
function keptReasonText(kept, nameSharedReason = false) {
  const known = kept.filter((item) => item.reason);
  const reasons = [...new Set(known.map((item) => item.reason))];
  if (!reasons.length) return null;
  if (reasons.length === 1) {
    return nameSharedReason
      ? `${joinNames(known.map((item) => item.label))}: ${reasons[0]}`
      : reasons[0];
  }
  return known.map((item) => `${item.label}: ${item.reason}`).join(" ");
}

// EE's "No size can run." (or "No templates can run here.") says what the
// banner's title says.
const RESTATES_TITLE =
  /^(?:no (?:offered )?|none of (?:(?:the )?offered |the |this workspace's )?)(?:sizes?|templates?(?: or images?)?)(?: on offer| this workspace offers)? (?:can|cannot|can't) (?:run|be used)(?: here| in this workspace| on this deployment)?[.!]?$/i;

/** A reason without the sentences that only say what the title says. */
function withoutTitle(reason) {
  return reason
    .split(/(?<=[.!?])\s+/)
    .filter((sentence) => sentence && !RESTATES_TITLE.test(sentence))
    .join(" ");
}

/**
 * Whether every named item was turned off by the person who runs the
 * deployment: the card gives each the same reason, OPERATOR_REASON.
 */
export function keptRestricted(kept) {
  return (
    Array.isArray(kept) &&
    kept.length > 0 &&
    kept.every((item) => item.reason === OPERATOR_REASON)
  );
}

/** Omit workspace admin directions when they're redundant or can't help. */
function readerReason(reason, omitAdminDirections) {
  if (!omitAdminDirections) return reason;
  return reason
    .split(/(?<=[.!?])\s+/)
    .filter((sentence) => !ABOUT_ADMINS.test(sentence))
    .join(" ");
}

/**
 * The refusal's meaning and next step. `canOffer` controls the destination;
 * `runnableNames` describes that destination but never changes the decision.
 * Settings already shows the reasons beside its kept rows.
 */
export function createRefusalCopy(
  refusal,
  {
    canEdit = false,
    canOffer = false,
    inSettings = false,
    kept = [],
    stored = null,
    runnable = canOffer,
    runnableNames = [],
    workspaceName,
  } = {},
) {
  if (!refusal) return null;
  const field = refusal.field;
  const card = REFUSAL_SECTIONS[field];
  const section = card ? (canOffer ? card : "docs") : "settings";
  const named = Boolean(card && kept?.length);
  const names = named ? kept.map((item) => item.label) : [];
  const restricted = named && keptRestricted(kept);
  const deploymentOnly = section === "docs";
  const defaultTitle = createRefusalTitle(refusal, {
    stored,
    canOffer: canOffer || runnable,
  });
  const label = joinNames(names);
  let title = defaultTitle ?? REFUSAL_FALLBACK_TITLE;
  if (deploymentOnly && named) {
    title = `Only ${DEPLOYMENT_ADMIN} can make ${label} available`;
  } else if (deploymentOnly && !runnable) {
    // Keep the distinction between the workspace's offer and the whole deployment.
    title = defaultTitle.replace(
      "on this deployment",
      "without a deployment change",
    );
  } else if (named) {
    title = restricted
      ? `${label} ${names.length === 1 ? "is" : "are"} restricted on this deployment`
      : `${label} can't run on this deployment`;
  }
  const reportedReason = withoutTitle(
    readerReason(customerSentences(refusal.reason), canEdit || deploymentOnly),
  );
  let body = null;
  if (!named) {
    body = reportedReason || null;
  } else if (!inSettings) {
    if (restricted && deploymentOnly) {
      body = `${label} ${names.length === 1 ? "is" : "are"} restricted on this deployment.`;
    } else if (!restricted) {
      body = keptReasonText(kept) || reportedReason || null;
    }
  }
  const next = deploymentOnly
    ? `Copy a request for ${DEPLOYMENT_ADMIN} — ${DEPLOYMENT_ADMIN_WHO}.${canEdit ? " If that's you, review the sandbox setup." : ""}`
    : settingsNext({
        field,
        canEdit,
        inSettings,
        runnableNames,
        workspaceName,
      });
  return {
    title,
    body,
    line: `${CREATE_BLOCKED_LINE} ${next}`,
    next,
    section,
    named,
    names,
    restricted,
    cause: (named && keptReasonText(kept, true)) || reportedReason || null,
  };
}

/** A completed read that still found a size or template refusal. */
export function refusalCheckResult({
  field,
  names = [],
  canEdit = false,
  at,
  restricted = false,
  cause,
  workspaceStep,
} = {}) {
  const plural = FIELD_PLURALS[field];
  const completed = formatCheckedAt(at);
  if (!plural || !completed) return null;
  const label = joinNames(names);
  const fallback = label
    ? `${label} still can't run here.`
    : `None of this workspace's ${plural} can run here.`;
  const finding = restricted
    ? `${label} ${names.length === 1 ? "is" : "are"} still restricted on this deployment.`
    : cause || fallback;
  return {
    title: "Creation is still blocked",
    checked: `Checked this deployment's ${plural} on ${completed}.`,
    cause: finding,
    next:
      workspaceStep ||
      (canEdit
        ? `Check the ${field} setup if that's you, or share this with ${DEPLOYMENT_ADMIN}.`
        : `Share this result with ${DEPLOYMENT_ADMIN}.`),
  };
}

/**
 * Why nothing can be created here: EE's sentences about this workspace (which
 * sizes or templates, and what a workspace admin can change), or Future AGI's
 * own line for the refused field when every sentence was meant for the
 * operator.
 */
export function createRefusalText(refusal) {
  if (!refusal) return null;
  return (
    customerSentences(refusal.reason) ||
    REFUSAL_HEADLINES[refusal.field] ||
    "New sandboxes cannot be created in this workspace right now."
  );
}

/**
 * Why New sandbox is off at the running cap, and what to do about it. EE
 * counts running sandboxes only (hibernated ones do not), and refuses a create
 * or a resume past the cap with 409 quota_exceeded. The page is at the cap
 * when the sandboxes it can see reach the limit; the workspace's own count is
 * at least that, so "at its limit" holds for a member who sees only their own.
 * `limit` is of runningLimit.js: a plan counts more than this workspace.
 * `own` can be seen here, `others` run too; `roleText` is why the reader's role
 * changes nothing here, when it does not.
 */
export function capReason(
  limit,
  { own, others = 0, isAdmin = false, roleText = "" } = {},
) {
  // Whoever may only look can stop nothing, whatever the number.
  if (roleText) return limitReached(limit, roleText);
  if (others > 0 && limit.by === "plan")
    return planReached(limit, own, isAdmin);
  // An owner or admin sees every sandbox of the workspace.
  if (others === 0 || isAdmin)
    return limitReached(
      limit,
      "Hibernate or delete one to start another; hibernated and paused sandboxes don't count.",
    );
  return limitReached(
    limit,
    own > 0
      ? "Hibernate or delete one of yours, or ask an owner or admin to stop another."
      : "None of them is yours: ask an owner or admin to stop one.",
  );
}

/**
 * A plan counts the whole organization. Those that can't be seen here run in
 * another workspace, where they can be the reader's own; for a member they can
 * also be a colleague's in this one.
 */
function planReached(limit, own, isAdmin) {
  if (!isAdmin)
    return limitReached(
      limit,
      "Some of them can run in other workspaces of your organization. Hibernate or delete one there or here, or ask an owner or admin to stop one.",
    );
  return limitReached(
    limit,
    own > 0
      ? "Some of them run in other workspaces of your organization. Hibernate or delete one there or here."
      : "They run in other workspaces of your organization. Hibernate or delete one there.",
  );
}

/** The code EE answers with when sandboxes can't run on this deployment. */
export const SANDBOXES_UNAVAILABLE = "sandboxes_unavailable";

// EE refuses a network-on start with 503 `sandboxes_unavailable` and one of
// these reasons. The shared copy for that code says "Sandboxes aren't turned on
// for this workspace", which is false here: network-off sandboxes still work.
const NETWORK_ON_REASONS = new Set([
  "egress_firewall_missing",
  "runsc_required",
  "sandbox_network_posture",
]);

/** caps.networkUnavailableCode when this workspace has not turned network on. */
export const WORKSPACE_NETWORK_DISABLED = "workspace_network_disabled";

/**
 * Why the create drawer offers network off only, by EE's
 * `networkUnavailableCode`: this workspace has not turned network on
 * (`workspace_network_disabled`), the deployment does not allow it
 * (`operator_network_disabled`), or the sandbox host lacks gVisor
 * (`runsc_required`). An older EE sends no code for the workspace case. EE's
 * own reason is written for whoever runs the deployment, so each cause is
 * worded here, and an unknown code gets the general deployment sentence.
 */
export function networkOffText(caps) {
  switch (caps?.networkUnavailableCode || null) {
    case null:
      return "This workspace offers sandboxes without a network only. The container has no network interface besides loopback.";
    case WORKSPACE_NETWORK_DISABLED:
      return "Network on is turned off for this workspace, so new sandboxes here start with the network off: no network interface besides loopback. A workspace owner or admin can turn it on in Sandbox settings.";
    case "operator_network_disabled":
      return "This deployment doesn't allow sandboxes with the network on, so new sandboxes here start with the network off: no network interface besides loopback. Whoever runs this deployment can allow it.";
    case "runsc_required":
      return "Sandboxes with the network on need the gVisor runtime, which this deployment's sandbox host doesn't have, so new sandboxes here start with the network off: no network interface besides loopback.";
    default:
      return "Sandboxes with the network on can't run on this deployment right now, so new sandboxes here start with the network off: no network interface besides loopback.";
  }
}

// A deployment that runs its sandboxes on a separate sandbox machine answers
// 503 `sandboxes_unavailable` with one of these reasons while that machine is
// out. Reading again helps with the first two once the machine answers again.
const SANDBOX_MACHINE_DOWN = new Set([
  "sandbox_host_unreachable",
  "sandbox_host_failed",
]);
const SANDBOX_MACHINE_REFUSED = "sandbox_host_refused";

/** The sandbox machine could not be reached or did not answer properly. */
export function isSandboxMachineDown(error) {
  return (
    error?.code === SANDBOXES_UNAVAILABLE &&
    SANDBOX_MACHINE_DOWN.has(error.reason)
  );
}

/** The sandbox machine did not accept this deployment's requests. */
export function isSandboxMachineRefused(error) {
  return (
    error?.code === SANDBOXES_UNAVAILABLE &&
    error.reason === SANDBOX_MACHINE_REFUSED
  );
}

/** A sandbox refusal can confirm off; a gateway timeout cannot, even with the same code. */
export function isSandboxesOff(error) {
  return (
    (error?.status === 409 || error?.status === 503) &&
    error.code === SANDBOXES_UNAVAILABLE &&
    !isSandboxMachineDown(error) &&
    !isSandboxMachineRefused(error)
  );
}

/**
 * 402: billing lets no sandbox start. The server's sentence says why; an older
 * server sends only a code word, as `reason` or as the message itself.
 */
export const isRefusedByBilling = (error) => error?.status === 402;
const billingWord = (error) =>
  [error.reason, error.message].find((text) =>
    /^[a-z][a-z0-9_]*$/.test(text || ""),
  );
const CREDIT_USED_UP = "insufficient_credits";
const PLAN_WITHOUT_SANDBOXES = "sandbox_concurrency_zero";
// What the server says when it has no sentence for its reason.
const SAYS_NO_CREDIT = /\binsufficient\b.*\bcredit/i;

function billingText(error) {
  const word = billingWord(error);
  if (/\s/.test(error.message || "")) {
    const isWrong =
      word && word !== CREDIT_USED_UP && SAYS_NO_CREDIT.test(error.message);
    if (!isWrong) return error.message;
  }
  return word === CREDIT_USED_UP
    ? "Your organization has no credit left, so nothing was started. An owner can add credit or choose a plan."
    : "Nothing was started: billing does not allow it at the moment. An owner can look under Billing.";
}

/** Whether another plan or more credit helps; an account on hold needs Billing. */
export function isForPlans(error) {
  const word = billingWord(error);
  return word
    ? [CREDIT_USED_UP, PLAN_WITHOUT_SANDBOXES].includes(word)
    : SAYS_NO_CREDIT.test(error.message || "");
}

/** The message for a failed create, resume or restore, in words that fit it. */
export function sandboxErrorText(error) {
  if (!error) return null;
  if (error.signInExpired) {
    return `${SIGN_IN_EXPIRED_TITLE}. Reload the page.`;
  }
  if (isRefusedByBilling(error)) return billingText(error);
  if (
    error.code === SANDBOXES_UNAVAILABLE &&
    NETWORK_ON_REASONS.has(error.reason)
  ) {
    return "Sandboxes with the network on can't start on this deployment right now, so nothing was started. Sandboxes with the network off are not affected.";
  }
  if (error.detail?.managedCode === "content_too_large")
    return "This sandbox holds more files than can be copied or saved at once. Delete large files you no longer need, then try again.";
  return error.message;
}

/** Shown under Pause: what it does and what happens after a day. */
export const PAUSE_HELPER =
  "Stops running programs and keeps this sandbox's files. Resume starts it again quickly. After 24 hours paused, it is stopped and saved.";

/**
 * Where Pause would be, when this deployment has sandbox pause turned off: the
 * sandbox's `actions.pause` is `{ available: false, reason }`, and a Pause call
 * answers 409 with `detail.reason` `pause_unavailable` and Hibernate as the
 * next step.
 */
export const PAUSE_UNAVAILABLE_TEXT =
  "Pausing isn't available on this deployment. Hibernate instead: it ends the programs running in this sandbox and keeps its files, and Resume starts it again.";

/** Said once a sandbox is hibernated: a job that ran in it does not go on. */
export const hibernatedText = (name) =>
  `Hibernated ${name}. Programs that ran in it have ended; its files are kept.`;

/** True when EE refused a Pause because the deployment has pause turned off. */
export function isPauseUnavailable(error) {
  return (
    error?.reason === "pause_unavailable" ||
    error?.detail?.reason === "pause_unavailable"
  );
}

/**
 * True when the sandbox view says this deployment has pause turned off
 * (`actions.pause: { available: false, reason }`), as opposed to a sandbox that
 * cannot be paused right now (no reason) or a view without pause at all.
 */
export function pauseOffOnDeployment(sandbox) {
  const pause = sandbox?.actions?.pause;
  return (
    pause !== null &&
    typeof pause === "object" &&
    pause.available === false &&
    typeof pause.reason === "string" &&
    pause.reason.length > 0
  );
}

/** True when the sandbox view offers Pause (`true`, or `{ available: true }`). */
export function pauseOffered(sandbox) {
  const pause = sandbox?.actions?.pause;
  return pause === true || pause?.available === true;
}

const STATE_WORDS = {
  hibernated: "hibernated",
  frozen: "frozen",
  recovery_required: "waiting to be recovered",
  paused: "paused",
  destroyed: "deleted",
};

/**
 * The message for a refused Pause. `state` is the sandbox's state when EE
 * names it (a 409 `conflict` carries `detail.state`), else the state read
 * back after the refusal.
 */
export function pauseErrorText(error, state) {
  if (!error) return null;
  if (error.code === "role_forbidden" && error.reason === "not_creator") {
    return "Only the person who created this sandbox can pause it.";
  }
  if (error.status === 404 || error.code === "not_found") {
    return "This sandbox no longer exists.";
  }
  if (error.code === "pause_unsupported") {
    return "Pausing isn't available for this sandbox.";
  }
  if (
    error.code === "provider_failed" &&
    error.reason === "pause_rollback_failed"
  ) {
    return "The sandbox couldn't be paused, and it is still running.";
  }
  if (isPauseUnavailable(error)) return PAUSE_UNAVAILABLE_TEXT;
  if (error.code === "conflict") {
    const words = STATE_WORDS[error.detail?.state ?? state] || "not running";
    return `This sandbox can't be paused while it is ${words}.`;
  }
  return sandboxErrorText(error);
}

/** The message for a failed Resume: the running-sandbox limit gets its own words. */
export function resumeErrorText(error) {
  if (error?.code === "quota_exceeded" && !isRefusedByBilling(error)) {
    return "You're at your running-sandbox limit. Stop or hibernate another sandbox, then resume this one.";
  }
  return sandboxErrorText(error);
}

export {
  OFF_TITLE,
  OFF_LINE_ADMIN,
  OFF_LINE_MEMBER,
  OFF_REASON_TITLE,
  offReasonNext,
  OFF_OLDER_SERVER,
  offRequestText,
  offDetailsText,
} from "./offStateCopy";

const requestWorkspace = (name) =>
  name ? `our ${name} workspace` : "our Future AGI workspace";

/** A member's request to change the offer, not to change the deployment. */
export function workspaceRefusalRequestText(
  workspaceName,
  field,
  runnableNames,
) {
  const plural = FIELD_PLURALS[field];
  const workspace = requestWorkspace(workspaceName);
  if (!plural)
    return `Could you change what's offered in Sandbox settings for ${workspace}? The current settings are blocking new sandbox creation.`;

  const offer =
    runnableNames.length === 1
      ? runnableNames[0]
      : runnableNames.length > 1
        ? `at least one of ${joinNames(runnableNames)}`
        : `a sandbox ${field} that can run here`;
  return `Could you offer ${offer} in Sandbox settings for ${workspace}? Our current ${plural} can't run here. This is blocking new sandbox creation.`;
}

/**
 * What an admin or a member sends the person who runs the deployment when
 * the workspace's sizes or templates can't run here (`field` "size" or
 * "template"). With `names` (the items the banner names) it asks about those;
 * with a confirmed cause it asks for a fix rather than an investigation.
 * A deployment restriction has its own request to turn the items on.
 */
export function refusalRequestText(
  workspaceName,
  field,
  { names = [], restricted = false, cause } = {},
) {
  const workspace = requestWorkspace(workspaceName);
  const what = field === "template" ? "templates" : "sizes";
  const one = field === "template" ? "template" : "size";
  const blocked = "This is blocking new sandbox creation.";
  if (names.length > 0) {
    const list = joinNames(names);
    const kind = names.length === 1 ? one : what;
    if (restricted)
      return `Could you turn on the ${list} sandbox ${kind} on this deployment for ${workspace}? ${names.length === 1 ? "It is" : "They are"} restricted on this deployment. ${blocked}`;
    if (cause)
      return `Could you fix what prevents the ${list} sandbox ${kind} from running on this deployment for ${workspace}? ${cause} ${blocked}`;
    return `Could you check why the ${list} sandbox ${kind} can't run on this deployment for ${workspace}? ${blocked}`;
  }
  if (cause)
    return `Could you make a sandbox ${one} available on this deployment for ${workspace}? ${cause} ${blocked}`;
  return `Could you check which sandbox ${what} this deployment can run for ${workspace}? None of the workspace's ${what} can run here. ${blocked}`;
}
