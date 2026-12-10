import {
  DEPLOYMENT_ADMIN,
  WORKSPACE_ADMIN,
  WORKSPACE_FALLBACK,
} from "./recipients";
import {
  CANONICAL_REASON_FAMILIES,
  projectRecovery,
  resolveRecovery,
} from "./recovery";
import { resolveOfferRecovery } from "./recoveryOffers";
import {
  isCurrentRecoveryModel,
  scopedRecoveryAnswer,
} from "./recoveryProvenance";

const components = new Set(["list", "settings", "record", "creation"]);
const causes = new Set([
  null,
  "HOST",
  "REASON",
  "SERVICE",
  "SIZE_NONE",
  "SIZE_SOME",
  "TEMPLATE_NONE",
  "TEMPLATE_SOME",
  "NEUTRAL",
  "READY",
]);
const offerCauses = new Set([
  "SIZE_NONE",
  "SIZE_SOME",
  "TEMPLATE_NONE",
  "TEMPLATE_SOME",
]);
const cards = new Set(["sizes", "templates"]);
const targets = new Map([
  ["copy-request", new Set([null])],
  ["copy-details", new Set([null])],
  ["check-again", new Set([null])],
  ["open-setup-guide", new Set(["setup-guide"])],
  ["open-updates", new Set(["updates"])],
  ["open-settings", cards],
  ["sign-in", new Set(["sign-in"])],
]);

const text = (value) => typeof value === "string" && value.trim() !== "";
const nullableText = (value) => value === null || text(value);
const owns = (value, key) => Object.prototype.hasOwnProperty.call(value, key);
const fields = (value, keys) =>
  value !== null &&
  typeof value === "object" &&
  !Array.isArray(value) &&
  Object.keys(value).length === keys.length &&
  keys.every((key) => owns(value, key));
const row = (value) =>
  fields(value, ["label", "value"]) && text(value.label) && text(value.value);
const count = (value) => Number.isSafeInteger(value) && value >= 0;

// Compare the closed K1 value tree without reimplementing its copy catalogue.
// In particular, a model from another snapshot can satisfy all the action and
// cause rules while carrying the wrong workspace, draft or result time.
function matchesProjection(actual, expected) {
  if (expected === null || typeof expected !== "object")
    return actual === expected;
  if (Array.isArray(expected)) {
    return (
      Array.isArray(actual) &&
      actual.length === expected.length &&
      expected.every((value, index) => matchesProjection(actual[index], value))
    );
  }
  const keys = Object.keys(expected);
  return (
    fields(actual, keys) &&
    keys.every((key) => matchesProjection(actual[key], expected[key]))
  );
}

function supportsCause(model, answer, viewer) {
  const { cause, destination } = model;
  if (!answer || answer.wire.origin !== "http") return cause === null;
  const { wire, caps } = answer;
  const canonical =
    ["reason", "message"].includes(wire.reasonAuthority) &&
    CANONICAL_REASON_FAMILIES.has(wire.reasonFamily);
  if (answer.source === "create") {
    const promoted =
      answer.primaryComponent === "list" &&
      wire.operation === "create" &&
      wire.create === "full-scope" &&
      wire.marker === "deployment-off" &&
      [409, 503].includes(wire.status) &&
      canonical;
    return cause === (promoted ? "REASON" : null);
  }
  if (
    answer.source !== "read" ||
    wire.operation !== answer.primaryComponent ||
    wire.failure
  )
    return cause === null;
  if (
    wire.marker === "deployment-off" &&
    [200, 409, 503].includes(wire.status)
  ) {
    if (canonical) return cause === "REASON";
    if (wire.status === 503) return cause === "SERVICE";
    return (
      cause ===
      (wire.reasonAuthority === "stock-or-absent" ? "HOST" : "NEUTRAL")
    );
  }
  if (wire.operation === "record")
    return (
      cause ===
      (wire.record === "opened" && wire.status === 200 ? "READY" : null)
    );
  if (wire.status !== 200 || !caps) return cause === null;
  // Revalidate offer targets against the current scoped facts and live role.
  // In particular, READY must not bypass a mixed offer's separate cap proof.
  const offer =
    caps.createRefusal || answer.offer
      ? resolveOfferRecovery(answer, viewer.canEdit === true)
      : null;
  if (offer)
    return (
      cause === offer.cause &&
      destination === (offer.destination ?? "deployment")
    );
  return cause === (caps.createRefusal || wire.marker ? "NEUTRAL" : "READY");
}

function validCreation(model, evidence, answer) {
  if (
    !nullableText(model.createReason) ||
    typeof model.canCreateNow !== "boolean"
  )
    return false;
  if (!model.canCreateNow)
    return (
      answer?.primaryComponent !== "list" ||
      !["list", "banner", "drawer"].includes(evidence.surface) ||
      model.cause === null ||
      text(model.createReason)
    );
  if (
    model.createReason !== null ||
    answer?.primaryComponent !== "list" ||
    answer.source !== "read" ||
    answer.wire.operation !== "list" ||
    answer.wire.status !== 200 ||
    answer.wire.marker !== null ||
    !answer.caps ||
    answer.caps.createRefusal !== null ||
    !["list", "banner", "drawer"].includes(evidence.surface) ||
    answer.candidates.ordinaryFormUsable !== true
  )
    return false;
  const { visibleActiveCount: active, maxActiveSandboxes: max } = answer.cap;
  if (!count(active) || (count(max) && active >= max)) return false;
  return (
    model.cause === "READY" ||
    // supportsCause already rechecked the current offer and its verified pair.
    (["SIZE_SOME", "TEMPLATE_SOME"].includes(model.cause) && count(max))
  );
}

function allowedAction(action, model, viewer, answer) {
  if (
    !fields(action, ["id", "label", "target"]) ||
    !text(action.label) ||
    !targets.get(action.id)?.has(action.target)
  )
    return false;
  switch (action.id) {
    case "open-settings":
      return viewer.canEdit === true && action.target === model.destination;
    case "open-updates":
      return (
        viewer.canEdit === true &&
        viewer.canOpenUpdates === true &&
        model.cause === "SERVICE"
      );
    case "open-setup-guide":
      return (
        viewer.canEdit === true &&
        (model.cause === "HOST" ||
          (model.cause === "REASON" &&
            answer?.wire?.reasonFamily === "remote_only"))
      );
    case "copy-details":
      return viewer.canEdit === true && model.cause === "SERVICE";
    default:
      return true;
  }
}

function validCheck(model, evidence, answer, viewer) {
  const { check } = model;
  if (
    !fields(check, ["component", "outcome", "lines", "secondary"]) ||
    check.component !== evidence.component ||
    !Array.isArray(check.lines)
  )
    return false;
  if (check.outcome === null)
    return check.lines.length === 0 && check.secondary === null;
  const accepted = evidence.check;
  const failure = check.outcome === "failed";
  if (
    !["same", "changed", "ready", "failed"].includes(check.outcome) ||
    evidence.interactions.checking ||
    !answer ||
    answer.identity !== accepted?.answerIdentity ||
    accepted.component !== check.component ||
    accepted.kind !== (failure ? "failure" : "answer") ||
    (failure ? !accepted.failure : answer.source !== "read") ||
    check.lines.length !== (check.outcome === "ready" ? 1 : 2) ||
    !check.lines.every(text) ||
    (check.outcome === "ready" &&
      model.cause !== "READY" &&
      !(
        evidence.component === "settings" &&
        viewer.canEdit === true &&
        answer.wire.status === 200 &&
        ["SIZE_NONE", "TEMPLATE_NONE"].includes(model.cause)
      ))
  )
    return false;
  if (accepted.failure?.kind !== "signed-out") return check.secondary === null;
  return (
    failure &&
    check.secondary?.id === "sign-in" &&
    allowedAction(check.secondary, model, viewer, answer)
  );
}

function validHandoff(model, viewer, answer) {
  const {
    cause,
    title,
    body,
    actor,
    change,
    destination,
    primary,
    secondary,
    request,
  } = model;
  if (
    !Array.isArray(body) ||
    !Array.isArray(secondary) ||
    !fields(request, [
      "recipient",
      "label",
      "text",
      "toast",
      "diagnosticRows",
      "visibleStatus",
    ]) ||
    !Array.isArray(request.diagnosticRows)
  )
    return false;
  const actions = [...(primary === null ? [] : [primary]), ...secondary];
  if (
    !actions.every(
      (action) =>
        action?.id !== "sign-in" && allowedAction(action, model, viewer, answer),
    ) ||
    new Set(actions.map(({ id }) => id)).size !== actions.length
  )
    return false;
  if (cause === null || cause === "READY")
    return (
      [
        title,
        actor,
        change,
        destination,
        primary,
        model.settingsSubtitle,
      ].every((value) => value === null) &&
      body.length === 0 &&
      actions.every(({ id }) => cause === "READY" && id === "check-again") &&
      [
        request.recipient,
        request.label,
        request.text,
        request.toast,
        request.visibleStatus,
      ].every((value) => value === null) &&
      request.diagnosticRows.length === 0
    );
  const repair = cards.has(destination);
  const editor = viewer.canEdit === true;
  const details = cause === "SERVICE" && editor;
  const copyId = details ? "copy-details" : "copy-request";
  const copy = actions.find(({ id }) => id === copyId);
  if (
    !(repair ? offerCauses.has(cause) : destination === "deployment") ||
    actor !== (repair ? "workspace-admin" : "deployment-admin") ||
    ![title, change, model.settingsSubtitle].every(text) ||
    body.length !== 2 ||
    !body.every(text) ||
    primary?.id !== (repair && editor ? "open-settings" : copyId) ||
    !secondary.some(({ id }) => id === "check-again") ||
    !copy ||
    actions.some(({ id }) => id.startsWith("copy-") && id !== copyId) ||
    request.recipient !==
      (repair || !editor ? WORKSPACE_ADMIN : DEPLOYMENT_ADMIN) ||
    request.label !== copy.label ||
    !text(request.text) ||
    !text(request.toast)
  )
    return false;
  if (!details)
    return (
      request.visibleStatus === null && request.diagnosticRows.length === 0
    );
  const { diagnosticRows, visibleStatus } = request;
  return (
    row(visibleStatus) &&
    visibleStatus.label === "Status" &&
    diagnosticRows.every(row) &&
    new Set(diagnosticRows.map(({ label }) => label)).size ===
      diagnosticRows.length &&
    diagnosticRows.some(
      ({ label, value }) => label === "Status" && value === visibleStatus.value,
    ) &&
    request.text ===
      diagnosticRows.map(({ label, value }) => `${label}: ${value}`).join("\n")
  );
}

// Check the explicit workspace fields independently of the stamp and the
// projection. The full comparison below also covers names embedded in prose.
function validWorkspaceRequest({ text: request, diagnosticRows }, viewer) {
  const workspace = viewer.workspaceName || WORKSPACE_FALLBACK;
  return (
    (request === null || request.startsWith(`Workspace: ${workspace}\n`)) &&
    diagnosticRows.every(
      ({ label, value }) => label !== "Workspace" || value === workspace,
    )
  );
}

/** Validate a resolver result before any renderer binds copy or navigation. */
export function guardRecovery(evidence, viewer, resolve = resolveRecovery) {
  try {
    const model = resolve(evidence, viewer);
    const answer = scopedRecoveryAnswer(evidence);
    if (
      isCurrentRecoveryModel(model, evidence, viewer) &&
      fields(model, [
        "cause",
        "title",
        "body",
        "actor",
        "change",
        "destination",
        "primary",
        "secondary",
        "request",
        "check",
        "canCreateNow",
        "createReason",
        "settingsSubtitle",
      ]) &&
      components.has(evidence.component) &&
      causes.has(model.cause) &&
      supportsCause(model, answer, viewer) &&
      validHandoff(model, viewer, answer) &&
      validWorkspaceRequest(model.request, viewer) &&
      validCreation(model, evidence, answer) &&
      validCheck(model, evidence, answer, viewer) &&
      matchesProjection(model, projectRecovery(evidence, viewer, answer))
    )
      return { model, fallback: false };
  } catch {
    // An unexpected resolver or projection failure must not enable actions.
  }
  return { model: null, fallback: true };
}
