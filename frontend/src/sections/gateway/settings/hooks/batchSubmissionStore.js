// The Batch Jobs dialog's current submission, kept in sessionStorage per
// organization, user and gateway so that a tab switch, browser back/forward or
// a reload (which remount the dialog) resumes it with the same Idempotency-Key
// instead of starting a new one. A record is written when an attempt is sent
// and is removed after a success, a definite error with no earlier unknown
// outcome, or an explicit discard: one that survives means an attempt may have
// been accepted.
//
// Every record belongs to a scope: the organization, the signed-in user and the
// gateway (batchSubmissionScope). The gateway id alone is not enough: it is the
// same ("default") in every organization, so after an organization switch or a
// sign-in as another account in the same tab, a record kept by gateway id only
// would be resumed, and retried as a new batch, under the wrong organization.
// Without a complete scope nothing is read or written. Sign-out and an
// organization switch also remove every record (clearAllBatchSubmissions).
//
// Storage can be missing or refuse access (private modes, blocked storage,
// quota): every access is wrapped. Every save and clear is also mirrored in a
// module-level copy, kept for the page session, which a load reads when the
// storage refuses access or holds no record for the scope. Without storage,
// a remount within the page session (a gateway switch, a settings tab switch,
// in-app back/forward) still resumes the submission; a reload loses it.
//
// This module imports nothing: sign-out and the organization switch import it.

// Every key this store writes starts with this; clearAllBatchSubmissions
// removes every key in this family, of any version.
const FAMILY = "agentcc-batch-submission:";
const PREFIX = `${FAMILY}v2:`;

// The scope a submission is kept under: organization, user and gateway, or
// null when any of them is not known (nothing is then read or written).
export function batchSubmissionScope(organizationId, userId, gatewayId) {
  const parts = [organizationId, userId, gatewayId];
  if (parts.some((part) => part === null || part === undefined || part === ""))
    return null;
  return parts.map((part) => encodeURIComponent(String(part))).join(":");
}

const storageKey = (scope) => `${PREFIX}${scope}`;

// The page session's copy of every stored submission, by scope.
const inMemory = new Map();

// Counts the clearAllBatchSubmissions calls of the page session. A mounted
// hook records the value it loaded its submission at; when the value has moved
// on, that submission was removed under it (an organization switch keeps the
// page's scope until its reload), so the hook drops it and loads again.
let generation = 0;

export function batchSubmissionsGeneration() {
  return generation;
}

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

function loadFromStorage(scope) {
  try {
    const raw = session().getItem(storageKey(scope));
    if (!raw) return null;
    return normalize(JSON.parse(raw));
  } catch {
    return null;
  }
}

export function loadBatchSubmission(scope) {
  if (!scope) return null;
  const stored = loadFromStorage(scope);
  if (stored) return stored;
  const kept = inMemory.get(scope);
  return kept ? { ...kept } : null;
}

export function saveBatchSubmission(scope, record) {
  if (!scope) return;
  const normalized = normalize(record);
  if (normalized) inMemory.set(scope, normalized);
  else inMemory.delete(scope);
  try {
    session().setItem(
      storageKey(scope),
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
export function markBatchSubmissionUnknown(scope, key) {
  const record = loadBatchSubmission(scope);
  if (!record || record.key !== key || record.hadUnknownOutcome) return;
  saveBatchSubmission(scope, { ...record, hadUnknownOutcome: true });
}

// Removes the stored submission. With a key, only if it is still the one with
// that key; with keepIfUnknown, not if any attempt of it had an unknown
// outcome.
export function clearBatchSubmission(scope, key, { keepIfUnknown } = {}) {
  if (!scope) return;
  if (key !== undefined) {
    const record = loadBatchSubmission(scope);
    if (!record || record.key !== key) return;
    if (keepIfUnknown && record.hadUnknownOutcome) return;
  }
  inMemory.delete(scope);
  try {
    session().removeItem(storageKey(scope));
  } catch {
    // Removed from memory only.
  }
}

// Removes every stored submission, of every organization, user and gateway,
// from memory and from sessionStorage. Called on sign-out and on an
// organization switch: the request bodies must not outlast the session they
// were entered in. The generation moves on and the memory copy is emptied
// first, so both happen even when the storage refuses access.
export function clearAllBatchSubmissions() {
  generation += 1;
  inMemory.clear();
  try {
    const storage = session();
    const keys = [];
    for (let i = 0; i < storage.length; i += 1) {
      const name = storage.key(i);
      if (typeof name === "string" && name.startsWith(FAMILY)) keys.push(name);
    }
    keys.forEach((name) => {
      try {
        storage.removeItem(name);
      } catch {
        // The others are still removed.
      }
    });
  } catch {
    // Removed from memory only.
  }
}

// Forgets the page session's copy, as a reload does. For tests: they clear
// sessionStorage between cases, and this copy outlives that.
export function forgetBatchSubmissionsInMemory() {
  inMemory.clear();
}
