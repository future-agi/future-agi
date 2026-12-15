import { useLayoutEffect, useMemo, useSyncExternalStore } from "react";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";

const STORAGE_KEY = "fagi.connectors.removalHold.v1";
const OWNER_PREFIX = "fagi.connector-removal:";
const DEADLINE_MS = 30_000;
const UUID = /^[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}$/i;
const PHASES = ["delete_sent", "response_lost", "response_received"];
const CLASSES = ["setup_only", "key_or_no_auth", "everyone"];
const OUTCOMES = ["unknown", "removed", "refused"];
const CLEANUP = ["unknown", "none", "pending"];
const VALID_FIELDS = new Set([
  "schema",
  "orgId",
  "appSlug",
  "viewerNamespace",
  "contextOwner",
  "operationId",
  "mintedAt",
  "phase",
  "actionClass",
  "localOutcome",
  "removalVersion",
  "gatewaySynced",
  "ownCleanup",
  "serverIds",
]);

export const NO_REMOVAL_STATUS =
  "We couldn't check the previous removal status.";
export const REMOVAL_NOT_SENT =
  "We couldn't track this removal. No request was sent.";
export const REMOVAL_READ_LIMIT =
  "This check refreshes the catalog and your account. It can't confirm the gateway update.";
export const REMOVAL_ACCESS_UNKNOWN =
  "Agents may still have access. This page can't check whether that access stopped.";
export const REMOVAL_SUPPORT =
  "Contact Future AGI support to check gateway access.";

const scopeKey = (orgId, appSlug) => `${orgId}:${appSlug}`;
const scopeId = (id) => typeof id === "string" && /^[\w.-]+$/.test(id);
const object = (value) =>
  value && typeof value === "object" && !Array.isArray(value);
const version = (value) => typeof value === "number" && Number.isFinite(value);
const isoTime = (value) =>
  typeof value === "string" &&
  Number.isFinite(Date.parse(value)) &&
  new Date(value).toISOString() === value;

// The tab's name belongs to the browsing context, not its storage copy.
// Keep our marker across native reload or a same-origin app navigation,
// but not a history-restored document (including Chromium's Duplicate tab).
// An opener/iframe or lack of independent context evidence fails closed.
function contextOwner() {
  if (window.top !== window || window.opener) return null;
  const name = window.name;
  const previousId = name?.startsWith(OWNER_PREFIX)
    ? name.slice(OWNER_PREFIX.length)
    : null;
  const [navigation] =
    window.performance.getEntriesByType?.("navigation") || [];
  const withinApp =
    navigation?.type === "navigate" &&
    document.referrer.startsWith(`${window.location.origin}/`);
  if (
    (navigation?.type === "reload" || withinApp) &&
    UUID.test(previousId || "")
  )
    return previousId;
  // Do not take over a name the application did not assign.
  if (name && !previousId) return null;
  const owner = window.crypto.randomUUID?.();
  if (!owner) return null;
  window.name = `${OWNER_PREFIX}${owner}`;
  return window.name === `${OWNER_PREFIX}${owner}` ? owner : null;
}

function validRecord(key, record) {
  return (
    object(record) &&
    record.schema === 1 &&
    Object.keys(record).every((field) => VALID_FIELDS.has(field)) &&
    scopeId(record.orgId) &&
    scopeId(record.appSlug) &&
    key === scopeKey(record.orgId, record.appSlug) &&
    scopeId(record.viewerNamespace) &&
    UUID.test(record.contextOwner) &&
    UUID.test(record.operationId) &&
    isoTime(record.mintedAt) &&
    PHASES.includes(record.phase) &&
    (!Object.hasOwn(record, "actionClass") ||
      CLASSES.includes(record.actionClass)) &&
    (!Object.hasOwn(record, "localOutcome") ||
      OUTCOMES.includes(record.localOutcome)) &&
    (record.removalVersion === null || version(record.removalVersion)) &&
    [true, false, null].includes(record.gatewaySynced) &&
    CLEANUP.includes(record.ownCleanup) &&
    Array.isArray(record.serverIds) &&
    record.serverIds.every(scopeId) &&
    (record.phase === "response_received" ||
      !record.localOutcome ||
      record.localOutcome === "unknown") &&
    (record.localOutcome === undefined ||
      record.localOutcome === "removed" ||
      (record.removalVersion === null && record.gatewaySynced === null))
  );
}

const NO_HOLDS = [];
const EMPTY = { viewer: null, records: {}, invalid: false };
let snapshot = EMPTY;
let owner;
const listeners = new Set();
const deadlines = new Map();
const getSnapshot = () => snapshot;
function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
function publish(next) {
  snapshot = next;
  listeners.forEach((listener) => listener());
}

function persist(records) {
  try {
    if (Object.keys(records).length)
      window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(records));
    else window.sessionStorage.removeItem(STORAGE_KEY);
    return true;
  } catch {
    return false;
  }
}

function activate(viewer) {
  if (viewer === snapshot.viewer) return;
  if (!viewer) {
    publish(EMPTY);
    return;
  }
  let raw;
  let records = {};
  let invalid = false;
  try {
    if (owner === undefined) owner = contextOwner();
    raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (raw !== null) {
      const parsed = JSON.parse(raw);
      if (!object(parsed)) throw new Error();
      for (const [key, record] of Object.entries(parsed)) {
        if (
          !validRecord(key, record) ||
          !owner ||
          record.contextOwner !== owner ||
          record.viewerNamespace !== viewer
        ) {
          invalid = true;
          continue;
        }
        records[key] =
          record.phase === "delete_sent" && !deadlines.has(record.operationId)
            ? { ...record, phase: "response_lost" }
            : record;
      }
      if (invalid || JSON.stringify(records) !== raw) persist(records);
    }
  } catch {
    invalid = true;
    records = {};
    if (raw !== undefined) persist(records);
  }
  publish({ viewer, records, invalid });
}

const current = (record) =>
  snapshot.viewer === record.viewerNamespace &&
  snapshot.records[scopeKey(record.orgId, record.appSlug)]?.operationId ===
    record.operationId;

function dismissInvalid() {
  if (snapshot.invalid) publish({ ...snapshot, invalid: false });
}

function stopDeadline(record) {
  window.clearTimeout(deadlines.get(record.operationId));
  deadlines.delete(record.operationId);
}

function update(record, patch) {
  if (!current(record)) return null;
  const key = scopeKey(record.orgId, record.appSlug);
  const next = { ...snapshot.records[key], ...patch };
  const records = { ...snapshot.records, [key]: next };
  // The write already left the browser. If storage becomes unavailable,
  // keep the in-memory hold; on reload delete_sent recovers as unknown.
  persist(records);
  publish({ ...snapshot, records });
  return next;
}

function loseResponse(record) {
  stopDeadline(record);
  if (
    snapshot.records[scopeKey(record.orgId, record.appSlug)]?.phase !==
    "delete_sent"
  )
    return;
  update(record, { phase: "response_lost" });
}

// The baseline backend has no reservation. This operation ID identifies
// only the local attempt; it is not sent as a server reservation or receipt.
export function beginRemovalHold({
  orgId,
  appSlug,
  viewer,
  actionClass,
  serverIds,
}) {
  if (
    !owner ||
    window.name !== `${OWNER_PREFIX}${owner}` ||
    !viewer ||
    viewer !== snapshot.viewer ||
    !scopeId(orgId) ||
    !scopeId(appSlug) ||
    !CLASSES.includes(actionClass)
  )
    return null;
  const key = scopeKey(orgId, appSlug);
  if (snapshot.records[key]) return null;
  const operationId = window.crypto.randomUUID?.();
  if (!operationId) return null;
  const record = {
    schema: 1,
    orgId,
    appSlug,
    viewerNamespace: viewer,
    contextOwner: owner,
    operationId,
    mintedAt: new Date().toISOString(),
    phase: "delete_sent",
    actionClass,
    localOutcome: "unknown",
    removalVersion: null,
    gatewaySynced: null,
    ownCleanup: "unknown",
    serverIds: [...new Set(serverIds.filter(scopeId))],
  };
  const records = { ...snapshot.records, [key]: record };
  if (!persist(records)) return null;
  deadlines.set(
    operationId,
    window.setTimeout(() => loseResponse(record), DEADLINE_MS),
  );
  publish({ ...snapshot, records });
  return record;
}

function matchesResponse(record, result) {
  return (
    (result?.app === undefined || result.app === record.appSlug) &&
    (result?.org_id === undefined || String(result.org_id) === record.orgId) &&
    (result?.operation_id === undefined ||
      result.operation_id === record.operationId)
  );
}

// Only the response to this request can teach the frontend-only record a
// local outcome. No inventory or start offer is equivalent to that response.
export function settleRemovalHold(record, { data, error }) {
  if (!current(record)) return;
  const result = data?.result;
  if (
    data?.status === true &&
    result?.app === record.appSlug &&
    matchesResponse(record, data) &&
    matchesResponse(record, result) &&
    Array.isArray(result.removed_servers)
  ) {
    stopDeadline(record);
    update(record, {
      phase: "response_received",
      localOutcome: "removed",
      removalVersion: version(result.version) ? result.version : null,
      serverIds: [
        ...new Set([
          ...record.serverIds,
          ...result.removed_servers.filter(scopeId),
        ]),
      ],
      gatewaySynced:
        typeof result.gateway_synced === "boolean"
          ? result.gateway_synced
          : null,
    });
    return "removed";
  }
  if (
    error?.status === false &&
    [400, 403, 404, 409].includes(error.statusCode) &&
    matchesResponse(record, error) &&
    matchesResponse(record, error.result)
  ) {
    stopDeadline(record);
    update(record, { phase: "response_received", localOutcome: "refused" });
  } else {
    loseResponse(record);
  }
  return null;
}

export function recordRemovalOwnCleanup(record, ownCleanup) {
  if (!current(record) || record.ownCleanup === ownCleanup) return;
  update(record, { ownCleanup });
}

export function clearRemovalHold(
  record,
  { explicit = false, freshAbsent = false } = {},
) {
  if (!current(record)) return false;
  const key = scopeKey(record.orgId, record.appSlug);
  const active = snapshot.records[key];
  if (
    active.phase === "delete_sent" ||
    (!explicit &&
      !(
        freshAbsent &&
        active.localOutcome === "removed" &&
        active.gatewaySynced === true &&
        version(active.removalVersion)
      ))
  )
    return false;
  const records = { ...snapshot.records };
  delete records[key];
  if (!persist(records)) return false;
  stopDeadline(record);
  publish({ ...snapshot, records });
  return true;
}

function useRemovalScope() {
  const { currentOrganizationId } = useOrganization();
  const { authenticated, user } = useSafeAuthContext();
  const orgId = String(currentOrganizationId ?? "");
  const id = authenticated ? String(user?.id ?? "") : "";
  // Auth provides an opaque account ID; never use the auth token or claims.
  const viewer = scopeId(id) ? id : null;
  return { orgId, viewer };
}

export function useRemovalHolds() {
  const { orgId, viewer } = useRemovalScope();
  const view = useSyncExternalStore(subscribe, getSnapshot, () => EMPTY);
  useLayoutEffect(() => activate(viewer), [viewer]);
  const verified = viewer && view.viewer === viewer;
  const holds = useMemo(
    () =>
      verified
        ? Object.values(view.records).filter((record) => record.orgId === orgId)
        : NO_HOLDS,
    [orgId, verified, view.records],
  );
  return {
    holds,
    orgId,
    viewer,
    invalid: Boolean(verified && view.invalid),
    dismissInvalid,
  };
}
