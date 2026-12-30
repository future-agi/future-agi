import {
  DEPLOYMENT_ADMIN,
  DEPLOYMENT_ADMIN_ROLE,
  RECOVERY_COPY_ACTIONS,
  WORKSPACE_ADMIN,
  WORKSPACE_FALLBACK,
  workspaceAdminWho,
} from "./recipients";
import { resolveOfferRecovery } from "./recoveryOffers";
import { scopedRecoveryAnswer, stampRecoveryModel } from "./recoveryProvenance";

const HOST_TIMING = "Check again after your deployment admin connects a host.";
const UNAVAILABLE_REASON = "Can't create sandboxes: Sandboxes are unavailable.";
const UNAVAILABLE_SUBTITLE =
  "Settings appear here when Sandboxes are available again.";
const RESTORE_ACCESS = "check Sandboxes and restore access";
const PASS_REQUEST = "Ask your workspace admin to pass the request on.";
const SHARE_REQUEST = "Share the request with your deployment admin.";
const SHARE_DETAILS = "Share the details with your deployment admin.";
const NOT_CONFIRMED =
  "Can't create sandboxes: availability could not be confirmed.";
const CAP_NEXT =
  "Hibernate or delete a running sandbox before creating another.";

const host = {
  cause: "HOST",
  title: "Sandboxes are off on this deployment",
  sentence: "No sandbox host is connected.",
  change: "connect a sandbox host to this deployment",
  createReason: "Can't create sandboxes: no sandbox host is connected.",
  settingsSubtitle:
    "Sizes, network and limits appear here once a sandbox host is connected.",
  headline: "Still off",
  next: HOST_TIMING,
};
const neutral = {
  cause: "NEUTRAL",
  title: host.title,
  sentence: "No reason was confirmed.",
  change: RESTORE_ACCESS,
  createReason: UNAVAILABLE_REASON,
  settingsSubtitle: UNAVAILABLE_SUBTITLE,
  headline: "Still unavailable",
  next: SHARE_REQUEST,
};
const service = {
  ...neutral,
  cause: "SERVICE",
  title: "Sandboxes are unavailable",
  sentence: "We don't know what's preventing Sandboxes from opening.",
  next: SHARE_DETAILS,
};
const reasons = new Map([
  [
    "upgrade",
    [
      "Sandboxes are paused during an upgrade.",
      "confirm when the upgrade is complete",
      "Can't create sandboxes: an upgrade is in progress.",
      "Try again after the upgrade finishes.",
    ],
  ],
  [
    "maintenance",
    [
      "Sandboxes are paused for maintenance.",
      "confirm when maintenance is complete",
      "Can't create sandboxes: maintenance is in progress.",
      "Try again after maintenance finishes.",
    ],
  ],
  [
    "plan",
    [
      "Your plan includes no sandboxes.",
      "switch to a plan that includes Sandboxes",
      "Can't create sandboxes: the current plan doesn't include Sandboxes.",
      "Check again after the plan includes Sandboxes.",
    ],
  ],
  [
    "artifact_store",
    [
      "Sandboxes need file storage and account services, and neither is connected.",
      "connect file storage and account services to this deployment",
      "Can't create sandboxes: file storage and account services aren't connected.",
      "Check again after both are connected.",
    ],
  ],
  [
    "product_withheld",
    [
      "Sandboxes are withheld on this deployment (product_withheld). Declare hosted_sandboxes in OMEGA_RELEASED_PARTS to enable Sandboxes.",
      "declare hosted_sandboxes in OMEGA_RELEASED_PARTS and enable Sandboxes on this deployment",
      "Can't create sandboxes: Sandboxes are withheld on this deployment (declare hosted_sandboxes).",
      "Check again after hosted_sandboxes is declared on this deployment.",
    ],
  ],
  [
    "remote_only",
    [
      "This deployment runs sandboxes on a dedicated sandbox machine only and has no local container engine configured.",
      "connect a sandbox machine to this deployment",
      "Can't create sandboxes: this deployment requires a dedicated sandbox machine.",
      "Check again after a sandbox machine is connected to this deployment.",
    ],
  ],
  [
    "disabled_config",
    [
      "Sandboxes are turned off in this deployment's configuration (OMEGA_WORKSPACE_SANDBOXES is off).",
      "enable Sandboxes and bind a container sandbox runtime on this deployment",
      "Can't create sandboxes: Sandboxes are turned off in this deployment's configuration.",
      "Check again after Sandboxes are enabled on this deployment.",
    ],
  ],
  [
    "no_container_binding",
    [
      "No container sandbox runtime is bound on this deployment (OMEGA_CONTAINER_SANDBOX=1).",
      "bind a container sandbox runtime on this deployment",
      "Can't create sandboxes: no container sandbox runtime is bound on this deployment.",
      "Check again after a container sandbox runtime is bound.",
    ],
  ],
  [
    "remote_not_ready",
    [
      "This deployment's sandbox host is not ready yet.",
      "check the sandbox host readiness and server logs",
      "Can't create sandboxes: this deployment's sandbox host is not ready.",
      "Try again after the sandbox host becomes ready.",
    ],
  ],
  [
    "accounts_plane",
    [
      "Sandboxes need account services, and none are wired on this deployment.",
      "connect account services to this deployment",
      "Can't create sandboxes: account services aren't connected.",
      "Check again after account services are connected.",
    ],
  ],
  [
    "cloud_only_conflict",
    [
      "Sandboxes are off because this cloud-only deployment is configured to target a sandbox host.",
      "fix the cloud-only and sandbox host configuration on this deployment",
      "Can't create sandboxes: cloud-only and sandbox host settings conflict.",
      "Check again after the deployment configuration is fixed.",
    ],
  ],
  [
    "both_roles_conflict",
    [
      "Sandboxes are off because this deployment has conflicting sandbox host and remote settings.",
      "remove one of the conflicting sandbox host or remote settings on this deployment",
      "Can't create sandboxes: sandbox host and remote settings conflict.",
      "Check again after the conflicting settings are removed.",
    ],
  ],
  [
    "runtime_config",
    [
      "Sandboxes are off due to a sandbox runtime configuration error on this deployment (check server logs).",
      "review the sandbox server logs and fix the runtime configuration",
      "Can't create sandboxes: the sandbox runtime failed to initialize.",
      "Check again after the runtime configuration is fixed.",
    ],
  ],
]);

export const CANONICAL_REASON_FAMILIES = new Set(reasons.keys());

function wireDiagnosis(wire) {
  if (
    wire.marker !== "deployment-off" ||
    ![200, 409, 503].includes(wire.status)
  )
    return null;
  // The wire adapter, not the resolver, resolves reason/message precedence.
  const reason = ["reason", "message"].includes(wire.reasonAuthority)
    ? reasons.get(wire.reasonFamily)
    : null;
  if (reason) {
    const [sentence, change, createReason, next] = reason;
    return {
      ...neutral,
      cause: "REASON",
      reasonFamily: wire.reasonFamily,
      title: "Sandboxes are unavailable on this deployment",
      sentence,
      change,
      createReason,
      next,
    };
  }
  if (wire.status === 503) return service;
  return wire.reasonAuthority === "stock-or-absent" ? host : neutral;
}

function diagnose(answer, canEdit) {
  if (!answer || answer.wire.origin !== "http") return null;
  const { wire, caps, source, primaryComponent } = answer;
  if (source === "create") {
    if (
      wire.operation !== "create" ||
      wire.create !== "full-scope" ||
      primaryComponent !== "list" ||
      ![409, 503].includes(wire.status)
    )
      return null;
    const diagnosis = wireDiagnosis(wire);
    return diagnosis?.cause === "REASON" ? diagnosis : null;
  }
  if (wire.operation !== primaryComponent || wire.failure) return null;
  if (primaryComponent === "record") {
    if (wire.record === "opened" && wire.status === 200)
      return { cause: "READY" };
    return wire.record === null ? wireDiagnosis(wire) : null;
  }
  const off = wireDiagnosis(wire);
  if (off) return off;
  if (wire.status !== 200 || !caps) return null;
  return (
    resolveOfferRecovery(answer, canEdit) ??
    (caps.createRefusal || wire.marker ? neutral : { cause: "READY" })
  );
}

function emptyModel(component) {
  return {
    cause: null,
    title: null,
    body: [],
    actor: null,
    change: null,
    destination: null,
    primary: null,
    secondary: [],
    request: {
      recipient: null,
      label: null,
      text: null,
      toast: null,
      diagnosticRows: [],
      visibleStatus: null,
    },
    check: { component, outcome: null, lines: [], secondary: null },
    canCreateNow: false,
    createReason: null,
    settingsSubtitle: null,
  };
}

const months = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];
function utcTime(epoch) {
  if (!Number.isFinite(epoch)) return null;
  const date = new Date(epoch);
  if (Number.isNaN(date.getTime())) return null;
  return `${date.getUTCDate()} ${months[date.getUTCMonth()]} ${date.getUTCFullYear()}, ${date.toISOString().slice(11, 19)} UTC`;
}

const action = (id, label, target = null) => ({ id, label, target });
const checkAgain = (evidence) =>
  action(
    "check-again",
    evidence.interactions.checking ? "Checking…" : "Check again",
  );
const hasWorkspaceRole = (viewer) =>
  viewer.role === "owner" || viewer.role === "admin";
const workspaceName = (viewer) => viewer.workspaceName || WORKSPACE_FALLBACK;
const readyHeadlines = {
  list: "The sandbox list is available",
  creation: "The sandbox list is available",
  settings: "Sandbox settings are available",
  record: "This sandbox opened",
};
const checkedScopes = {
  list: "Sandboxes availability",
  settings: "Sandbox settings",
  record: "This sandbox",
};

function diagnosticRows(answer, workspace, time) {
  const { version: reportedVersion, redactedMessage } =
    answer.wire.diagnostic ?? {};
  const version =
    typeof reportedVersion === "string" &&
    /^v?\d{1,5}(?:\.\d{1,5}){1,3}(?:[-+][a-z0-9.-]{1,24})?$/i.test(
      reportedVersion,
    )
      ? reportedVersion
      : null;
  return [
    ["Workspace", workspace],
    ["What was checked", checkedScopes[answer.primaryComponent]],
    ["Finding", service.sentence],
    ["Status", "503 — unavailable"],
    ["Version", version ?? "Not reported by the server"],
    ...(!version
      ? [
          [
            "Possible explanation",
            "This deployment may be running an older version. This check did not confirm that.",
          ],
        ]
      : []),
    ...(redactedMessage === true
      ? [["Server message", "Not available to share"]]
      : []),
    ["Checked at", time],
    ["Requested change", `Please ${RESTORE_ACCESS}.`],
  ].map(([label, value]) => ({ label, value }));
}

function handoff(model, diagnosis, answer, evidence, viewer) {
  const {
    title,
    sentence,
    change,
    destination = "deployment",
    settingsSubtitle,
  } = diagnosis;
  const canEdit = viewer.canEdit === true;
  const workspace = workspaceName(viewer);
  const workspaceRole = workspaceAdminWho(workspace);
  const workspaceRepair = destination !== "deployment";
  const details = diagnosis.cause === "SERVICE" && canEdit;
  const recipient =
    workspaceRepair || !canEdit ? WORKSPACE_ADMIN : DEPLOYMENT_ADMIN;
  const { label, toast } = details
    ? RECOVERY_COPY_ACTIONS.deploymentDetails
    : recipient === WORKSPACE_ADMIN
      ? RECOVERY_COPY_ACTIONS.workspaceRequest
      : RECOVERY_COPY_ACTIONS.deploymentRequest;
  const copy = action(details ? "copy-details" : "copy-request", label);
  const secondary = [];
  let actorSentence;
  let instruction;
  if (workspaceRepair) {
    actorSentence = !canEdit
      ? `Ask ${WORKSPACE_ADMIN} (${workspaceRole}) to ${change}.`
      : hasWorkspaceRole(viewer)
        ? `As a workspace admin (${workspaceRole}), you can ${change}.`
        : `You can ${change} in Sandbox settings.`;
    instruction = `In Sandbox settings, please ${change}.`;
    if (canEdit) secondary.push(copy);
  } else if (canEdit) {
    actorSentence = `Ask ${DEPLOYMENT_ADMIN} (${DEPLOYMENT_ADMIN_ROLE}) to ${change}.`;
    instruction = `Please ${change}.`;
    if (
      diagnosis.cause === "HOST" ||
      diagnosis.reasonFamily === "remote_only"
    )
      secondary.push(
        action("open-setup-guide", "Open setup guide", "setup-guide"),
      );
    if (details && viewer.canOpenUpdates === true)
      secondary.push(action("open-updates", "Open Updates", "updates"));
  } else {
    actorSentence = `Send the copied request to ${WORKSPACE_ADMIN} (${workspaceRole}) so they can ask ${DEPLOYMENT_ADMIN_ROLE} to ${change}.`;
    instruction = `Please pass this to the deployment admin and ask them to ${change}.`;
  }
  secondary.push(checkAgain(evidence));
  const time = utcTime(answer.checkedAt) ?? "Not recorded";
  const rows = details ? diagnosticRows(answer, workspace, time) : [];
  const lines = details
    ? rows.map((row) => `${row.label}: ${row.value}`)
    : [
        `Workspace: ${workspace}`,
        sentence,
        ...(diagnosis.requestFacts ?? []),
        ...(diagnosis.cause === "SERVICE" ? ["Status: 503"] : []),
        instruction,
        `Checked at: ${time}`,
      ];
  return {
    ...model,
    title,
    body: [sentence, actorSentence],
    actor: workspaceRepair ? "workspace-admin" : "deployment-admin",
    change,
    destination,
    primary:
      workspaceRepair && canEdit
        ? action("open-settings", "Open Sandbox settings", destination)
        : copy,
    secondary,
    request: {
      recipient,
      label,
      text: lines.join("\n"),
      toast,
      diagnosticRows: rows,
      visibleStatus: details
        ? rows.find((row) => row.label === "Status")
        : null,
    },
    settingsSubtitle,
  };
}

const failureLines = {
  offline: "You're offline. Reconnect and try again.",
  network:
    "Your browser couldn't reach the server. Check your connection, then try again.",
  timeout: "The check took too long. Try again in a moment.",
  "http-504": "The server didn't get an answer in time. Try again in a moment.",
  "signed-out": "Your Future AGI session ended. Sign in again.",
  "reauth-required":
    "Future AGI needs a recent check that it's you. Confirm it's you if the page asks, then check again.",
  "sign-in-unconfirmed":
    "We couldn't confirm your sign-in. Reload the page and try again.",
  "session-unavailable": "We couldn't start the check. Try again in a moment.",
  "session-invalid": "We couldn't start the check. Try again in a moment.",
  other: "The check didn't complete. Try again in a moment.",
};

function failureLine({ kind, retryAfter }, viewer, workspaceAdminDefined) {
  if (kind === "session-refused") {
    const definition = workspaceAdminDefined
      ? ""
      : ` (${workspaceAdminWho(workspaceName(viewer))})`;
    return `Your sign-in doesn't have access to finish this check. Ask ${WORKSPACE_ADMIN}${definition} to check your access to Sandboxes.`;
  }
  if (kind === "session-throttled") {
    const wait =
      Number.isFinite(retryAfter) && retryAfter >= 0
        ? `${retryAfter} second${retryAfter === 1 ? "" : "s"}`
        : "a few seconds";
    return `Wait ${wait}, then try again.`;
  }
  return failureLines[kind] ?? failureLines.other;
}

const knownCount = (value) => Number.isSafeInteger(value) && value >= 0;

function capComparison({ visibleActiveCount: count, maxActiveSandboxes: max }) {
  if (!knownCount(count) || !knownCount(max)) return null;
  return count >= max ? "reached" : "below";
}

function recoveryNext(diagnosis, viewer) {
  if (diagnosis.destination) {
    return viewer.canEdit === true
      ? `Open Sandbox settings to ${diagnosis.change}.`
      : `Ask ${WORKSPACE_ADMIN} to ${diagnosis.change}.`;
  }
  if (
    viewer.canEdit !== true &&
    ["SERVICE", "NEUTRAL"].includes(diagnosis.cause)
  )
    return PASS_REQUEST;
  return diagnosis.next;
}

function checkResult(evidence, answer, diagnosis, viewer, cap) {
  const { component, check, interactions } = evidence;
  const empty = { component, outcome: null, lines: [], secondary: null };
  if (
    interactions.checking ||
    !check ||
    check.component !== component ||
    check.answerIdentity !== answer.identity
  )
    return empty;
  const time = utcTime(check.completedAt);
  if (!time) return empty;
  const suffix =
    check.sameSecondOrdinal === 2
      ? " (again)"
      : check.sameSecondOrdinal > 2
        ? ` (check ${check.sameSecondOrdinal} this second)`
        : "";
  const checked = ` — checked ${time}${suffix}`;
  const result = (outcome, lines, secondary = null) => ({
    component,
    outcome,
    lines,
    secondary,
  });
  const { cause, runnable } = diagnosis;
  if (check.kind === "failure" && check.failure) {
    // The current authority may reproject a held mixed answer as READY. Its
    // accepted failure still belongs to the same read and verification slot.
    return result(
      "failed",
      [
        `Couldn't confirm availability — tried ${time}${suffix}`,
        failureLine(
          check.failure,
          viewer,
          interactions.workspaceAdminDefined ||
            (interactions.bodyVisible &&
              cause !== "READY" &&
              (viewer.canEdit !== true ||
                (diagnosis.destination != null && hasWorkspaceRole(viewer)))),
        ),
      ],
      check.failure.kind === "signed-out"
        ? action("sign-in", "Sign in", "sign-in")
        : null,
    );
  }
  // The owner has already applied the issue fence. An accepted result may
  // outlive its original answer ticket on a same-identity passive refresh.
  if (check.kind !== "answer" || answer.source !== "read") return empty;
  const settingsOpenedWithRefusal =
    component === "settings" &&
    viewer.canEdit === true &&
    answer.wire.status === 200 &&
    ["SIZE_NONE", "TEMPLATE_NONE"].includes(cause);
  if (cause === "READY" || settingsOpenedWithRefusal) {
    return result("ready", [`${readyHeadlines[component]}${checked}`]);
  }
  const mixed = runnable != null;
  const capped = mixed && cap === "reached";
  const headline = capped ? "Workspace limit reached" : diagnosis.headline;
  const next = capped
    ? CAP_NEXT
    : mixed
      ? cap === "below"
        ? `${runnable} can run here. The workspace's running limit still applies.`
        : NOT_CONFIRMED
      : recoveryNext(diagnosis, viewer);
  if (
    check.previousIdentity !== null &&
    check.previousIdentity !== answer.identity
  ) {
    return result("changed", [
      `Availability changed${checked}`,
      interactions.bodyVisible ? next : diagnosis.sentence,
    ]);
  }
  return result("same", [`${headline}${checked}`, next]);
}

// Keep the canonical projection separate from the guarded resolver entry point
// so a fault in that entry point cannot be used as its own reference result.
export function projectRecovery(evidence, viewer, answer) {
  const diagnosis = diagnose(answer, viewer.canEdit === true);
  const model = emptyModel(evidence.component);
  if (!diagnosis) return model;
  const { cause, runnable } = diagnosis;
  const cap = capComparison(answer.cap);
  const listEntry =
    answer.primaryComponent === "list" &&
    ["list", "banner", "drawer"].includes(evidence.surface);
  const mixed = runnable != null;
  model.cause = cause;
  model.canCreateNow =
    listEntry &&
    knownCount(answer.cap.visibleActiveCount) &&
    cap !== "reached" &&
    answer.candidates.ordinaryFormUsable === true &&
    (mixed ? cap === "below" : cause === "READY");
  if (diagnosis.createReason) model.createReason = diagnosis.createReason;
  else if (listEntry && !model.canCreateNow) {
    const max = answer.cap.maxActiveSandboxes;
    model.createReason =
      cap === "reached"
        ? `Can't create sandboxes: this workspace is at its limit of ${max} running sandbox${max === 1 ? "" : "es"}.`
        : NOT_CONFIRMED;
  }
  model.check = checkResult(evidence, answer, diagnosis, viewer, cap);
  if (cause !== "READY")
    return handoff(model, diagnosis, answer, evidence, viewer);
  if (evidence.component === "list" && evidence.interactions.returnCheck)
    model.secondary.push(checkAgain(evidence));
  return model;
}

export function resolveRecovery(evidence, viewer) {
  const answer = scopedRecoveryAnswer(evidence);
  return stampRecoveryModel(
    projectRecovery(evidence, viewer, answer),
    evidence,
    viewer,
    answer,
  );
}

function actionHelp(evidence, viewer, model) {
  const { cause, request, secondary, primary, check } = model;
  const admin = viewer.canEdit === true;
  const guide =
    (cause === "HOST" || cause === "REASON") &&
    admin &&
    secondary.some(({ id }) => id === "open-setup-guide");
  const updates =
    cause === "SERVICE" &&
    admin &&
    viewer.canOpenUpdates === true &&
    secondary.some(({ id }) => id === "open-updates");
  const workspace = workspaceName(viewer);
  const workspaceCopy =
    request.recipient === WORKSPACE_ADMIN &&
    [primary, ...secondary].some((item) => item?.id === "copy-request");
  const hasCheck = secondary.some(({ id }) => id === "check-again");
  let timing = null;
  if (cause === "HOST" && hasCheck) timing = HOST_TIMING;
  if (cause === "REASON" && hasCheck)
    timing =
      reasons.get(scopedRecoveryAnswer(evidence)?.wire.reasonFamily)?.[3] ??
      null;
  if (check.lines[1] === timing) timing = null;
  if (guide && evidence.interactions.openedSetup)
    timing =
      "The setup guide opened in a new tab. Come back and select Check again after a host is connected.";
  return {
    operator: guide
      ? "If you run this deployment, open the setup guide to connect a host. If someone else runs it, copy the request for them."
      : null,
    timing,
    host:
      cause === "HOST"
        ? "A sandbox host is a machine that gives agents an isolated place to run code."
        : null,
    member:
      !admin && workspaceCopy
        ? `Not sure who ${WORKSPACE_ADMIN} is? Ask the person who invited you, or ask in your team channel: 'Who is ${workspaceAdminWho(workspace)}?' Then send them the copied request. If neither is available, send the request to your organization's IT or help desk.`
        : null,
    updates: updates
      ? "See whether a newer version is available. An update isn't a confirmed fix."
      : null,
    recipientDefinition:
      admin &&
      workspaceCopy &&
      !hasWorkspaceRole(viewer) &&
      !evidence.interactions.workspaceAdminDefined
        ? workspaceAdminWho(workspace)
        : null,
  };
}

const checkLabels = {
  list: "Sandboxes availability check",
  settings: "Sandbox settings check",
  record: "Sandbox detail check",
  creation: "Sandbox creation check",
};
export const recoveryCopy = {
  actionHelp,
  checkLabel: (component) => checkLabels[component],
  recordHint:
    "Use Check again here to check this sandbox. To check the workspace list, open Sandboxes.",
  initialChecked(evidence) {
    if (evidence.interactions.hasStartedManualCheck) return null;
    const answer = scopedRecoveryAnswer(evidence);
    if (answer?.source !== "read") return null;
    const diagnosis = diagnose(answer, true);
    if (!diagnosis || diagnosis.cause === "READY") return null;
    const time = utcTime(answer.checkedAt);
    return time ? `Last checked ${time}` : null;
  },
  copyUi: {
    disclosure: "Show what will be copied",
    copied: "Copied",
    failed: "Couldn't copy the request. Try again.",
    fallbackLabel: "Request text",
  },
};
