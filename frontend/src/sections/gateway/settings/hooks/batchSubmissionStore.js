// The Batch Jobs dialog's current submission, kept in sessionStorage per
// gateway so that a tab switch, browser back/forward or a reload (which
// remount the dialog) resumes it with the same Idempotency-Key instead of
// starting a new one. A record is written when an attempt is sent and is
// removed after a success, a definite error with no earlier unknown outcome,
// or an explicit discard: one that survives means an attempt may have been
// accepted.
//
// Storage can be missing or refuse access (private modes, blocked storage,
// quota): every access is wrapped. Every save and clear is also mirrored in a
// module-level copy, kept for the page session, which a load reads when the
// storage refuses access or holds no record for the gateway. Without storage,
// a remount within the page session (a gateway switch, a settings tab switch,
// in-app back/forward) still resumes the submission; a reload loses it.

const PREFIX = "agentcc-batch-submission:v1:";

const storageKey = (gatewayId) => `${PREFIX}${gatewayId}`;

// The page session's copy of every gateway's stored submission, by gateway id.
const inMemory = new Map();

// Reading the property itself can throw (a SecurityError where storage is
// blocked), so it is read inside the callers' try blocks.
const session = () => globalThis.sessionStorage;

const isValidRecord = (r) =>
  r !== null &&
  typeof r === "object" &&
  typeof r.key === "string" &&
  r.key.length > 0 &&
  Number.isFinite(r.createdAt) &&
  Array.isArray(r.requests) &&
  r.requests.length > 0;

// The record in the shape every caller gets, or null when it is not valid.
function normalize(record) {
  if (!isValidRecord(record)) return null;
  const concurrency = Number(record.maxConcurrency);
  return {
    key: record.key,
    createdAt: record.createdAt,
    hadUnknownOutcome: Boolean(record.hadUnknownOutcome),
    requests: record.requests,
    maxConcurrency:
      Number.isInteger(concurrency) && concurrency >= 1 && concurrency <= 50
        ? concurrency
        : 5,
  };
}

function loadFromStorage(gatewayId) {
  try {
    const raw = session().getItem(storageKey(gatewayId));
    if (!raw) return null;
    return normalize(JSON.parse(raw));
  } catch {
    return null;
  }
}

export function loadBatchSubmission(gatewayId) {
  if (!gatewayId) return null;
  const stored = loadFromStorage(gatewayId);
  if (stored) return stored;
  const kept = inMemory.get(gatewayId);
  return kept ? { ...kept } : null;
}

export function saveBatchSubmission(gatewayId, record) {
  if (!gatewayId) return;
  const normalized = normalize(record);
  if (normalized) inMemory.set(gatewayId, normalized);
  else inMemory.delete(gatewayId);
  try {
    session().setItem(
      storageKey(gatewayId),
      JSON.stringify({
        key: record.key,
        createdAt: record.createdAt,
        hadUnknownOutcome: Boolean(record.hadUnknownOutcome),
        requests: record.requests,
        maxConcurrency: record.maxConcurrency,
      }),
    );
  } catch {
    // Kept in memory only.
  }
}

// Marks the stored submission as having had an unknown outcome, only if it is
// still the one with this key: a late answer never recreates a discarded
// record or touches a newer submission's.
export function markBatchSubmissionUnknown(gatewayId, key) {
  const record = loadBatchSubmission(gatewayId);
  if (!record || record.key !== key || record.hadUnknownOutcome) return;
  saveBatchSubmission(gatewayId, { ...record, hadUnknownOutcome: true });
}

// Removes the stored submission. With a key, only if it is still the one with
// that key; with keepIfUnknown, not if any attempt of it had an unknown
// outcome.
export function clearBatchSubmission(gatewayId, key, { keepIfUnknown } = {}) {
  if (!gatewayId) return;
  if (key !== undefined) {
    const record = loadBatchSubmission(gatewayId);
    if (!record || record.key !== key) return;
    if (keepIfUnknown && record.hadUnknownOutcome) return;
  }
  inMemory.delete(gatewayId);
  try {
    session().removeItem(storageKey(gatewayId));
  } catch {
    // Removed from memory only.
  }
}

// Forgets the page session's copy, as a reload does. For tests: they clear
// sessionStorage between cases, and this copy outlives that.
export function forgetBatchSubmissionsInMemory() {
  inMemory.clear();
}
