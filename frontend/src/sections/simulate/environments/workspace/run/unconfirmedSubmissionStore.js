import {
  SS_KEY_ORG_ID,
  SS_KEY_USER_ID,
  SS_KEY_WORKSPACE_ID,
} from "src/utils/sessionKeys";
import { RUN_SUBMIT_OUTCOME } from "./liveRunPlan.constants";

/**
 * @typedef {object} UnconfirmedSubmission
 * @property {string} code
 * @property {string | null} idempotencyKey
 */

/**
 * Whose submission it is; one left out reads as "default".
 * @typedef {object} SubmissionScope
 * @property {string} userId
 * @property {string} orgId
 * @property {string} workspaceId
 */

const STORAGE_PREFIX = "simulate.liveView.unconfirmedRunSubmission";
const DEFAULT_SCOPE = "default";
/** @type {Map<string, UnconfirmedSubmission>} */
const memoryStore = new Map();
const memoryOnlyKeys = new Set();
const inFlightTokensByKey = new Map();
const listeners = new Set();

const notifyListeners = () => {
  listeners.forEach((listener) => {
    try {
      listener();
    } catch {
      // Never let one subscriber break store notifications.
    }
  });
};

const getSessionStorage = () => {
  try {
    return typeof window !== "undefined" ? window.sessionStorage : null;
  } catch {
    return null;
  }
};

const scopeSegment = (sessionKey) => {
  const storage = getSessionStorage();
  if (!storage) return DEFAULT_SCOPE;
  try {
    const value = storage.getItem(sessionKey);
    return value ? String(value) : DEFAULT_SCOPE;
  } catch {
    return DEFAULT_SCOPE;
  }
};

const normalizeScope = (scope) => ({
  userId: scope?.userId ? String(scope.userId) : DEFAULT_SCOPE,
  orgId: scope?.orgId ? String(scope.orgId) : DEFAULT_SCOPE,
  workspaceId: scope?.workspaceId ? String(scope.workspaceId) : DEFAULT_SCOPE,
});

/** @returns {SubmissionScope} */
export const captureUnconfirmedSubmissionScope = () => ({
  userId: scopeSegment(SS_KEY_USER_ID),
  orgId: scopeSegment(SS_KEY_ORG_ID),
  workspaceId: scopeSegment(SS_KEY_WORKSPACE_ID),
});

/**
 * @param {Partial<SubmissionScope> | null} [firstScope]
 * @param {Partial<SubmissionScope> | null} [secondScope]
 */
export const isSameUnconfirmedSubmissionScope = (firstScope, secondScope) => {
  const first = normalizeScope(firstScope);
  const second = normalizeScope(secondScope);
  return (
    first.userId === second.userId &&
    first.orgId === second.orgId &&
    first.workspaceId === second.workspaceId
  );
};

/**
 * @param {string} envId
 * @param {Partial<SubmissionScope> | null} [scope] The signed-in user's, when left out.
 */
export const unconfirmedSubmissionStorageKey = (envId, scope = null) => {
  const resolved = scope
    ? normalizeScope(scope)
    : captureUnconfirmedSubmissionScope();
  return `${STORAGE_PREFIX}:${resolved.userId}:${resolved.orgId}:${resolved.workspaceId}:${envId}`;
};

const isValidSubmission = (record) =>
  Boolean(
    record &&
      record.code === RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED &&
      typeof record.idempotencyKey === "string" &&
      record.idempotencyKey.length > 0,
  );

/** @param {() => void} listener */
export const subscribeUnconfirmedSubmissionStore = (listener) => {
  if (typeof listener !== "function") return () => {};
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
};

/**
 * @param {string | null | undefined} envId
 * @param {Partial<SubmissionScope> | null} [scope]
 * @returns {UnconfirmedSubmission | null}
 */
export const readUnconfirmedSubmission = (envId, scope = null) => {
  if (!envId) return null;
  const key = unconfirmedSubmissionStorageKey(envId, scope);
  const storage = getSessionStorage();
  if (storage) {
    try {
      const raw = storage.getItem(key);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (isValidSubmission(parsed)) {
          const cached = memoryStore.get(key);
          if (
            cached &&
            cached.code === parsed.code &&
            cached.idempotencyKey === parsed.idempotencyKey
          ) {
            return cached;
          }
          memoryStore.set(key, parsed);
          return parsed;
        }
      }
      if (!memoryOnlyKeys.has(key)) {
        memoryStore.delete(key);
        return null;
      }
    } catch {
      // Ignore storage access or malformed JSON and fall back to memory.
    }
  }
  const cached = memoryStore.get(key) ?? null;
  return isValidSubmission(cached) ? cached : null;
};

/**
 * @param {string | null | undefined} envId
 * @param {UnconfirmedSubmission} submission Not kept without an idempotency key.
 * @param {Partial<SubmissionScope> | null} [scope]
 */
export const writeUnconfirmedSubmission = (envId, submission, scope = null) => {
  if (!envId || !isValidSubmission(submission)) return;
  const key = unconfirmedSubmissionStorageKey(envId, scope);
  const record = {
    code: submission.code,
    idempotencyKey: submission.idempotencyKey,
  };
  memoryStore.set(key, record);
  let persisted = false;
  const storage = getSessionStorage();
  if (storage) {
    try {
      storage.setItem(key, JSON.stringify(record));
      persisted = true;
    } catch {
      persisted = false;
    }
  }
  if (persisted) {
    memoryOnlyKeys.delete(key);
  } else {
    memoryOnlyKeys.add(key);
  }
  notifyListeners();
};

/**
 * @param {string | null | undefined} envId
 * @param {Partial<SubmissionScope> | null} [scope]
 * @param {{ expectedKey?: string | null }} [options] With a key, clears only that submission.
 */
export const clearUnconfirmedSubmission = (
  envId,
  scope = null,
  { expectedKey = null } = {},
) => {
  if (!envId) return false;
  if (expectedKey != null) {
    const current = readUnconfirmedSubmission(envId, scope);
    if (!current || current.idempotencyKey !== expectedKey) {
      return false;
    }
  }
  const key = unconfirmedSubmissionStorageKey(envId, scope);
  memoryStore.delete(key);
  memoryOnlyKeys.delete(key);
  const storage = getSessionStorage();
  if (storage) {
    try {
      storage.removeItem(key);
    } catch {
      // Ignore storage access errors.
    }
  }
  notifyListeners();
  return true;
};

/**
 * @param {string | null | undefined} envId
 * @param {symbol | string} token
 * @param {Partial<SubmissionScope> | null} [scope]
 */
export const markSubmissionInFlight = (envId, token, scope = null) => {
  if (!envId || !token) return;
  const key = unconfirmedSubmissionStorageKey(envId, scope);
  let tokens = inFlightTokensByKey.get(key);
  if (!tokens) {
    tokens = new Set();
    inFlightTokensByKey.set(key, tokens);
  }
  tokens.add(token);
  notifyListeners();
};

/**
 * @param {string | null | undefined} envId
 * @param {symbol | string} token
 * @param {Partial<SubmissionScope> | null} [scope]
 */
export const clearSubmissionInFlight = (envId, token, scope = null) => {
  if (!envId || !token) return;
  const key = unconfirmedSubmissionStorageKey(envId, scope);
  const tokens = inFlightTokensByKey.get(key);
  if (!tokens) return;
  tokens.delete(token);
  if (tokens.size === 0) {
    inFlightTokensByKey.delete(key);
  }
  notifyListeners();
};

/**
 * @param {string | null | undefined} envId
 * @param {Partial<SubmissionScope> | null} [scope]
 */
export const isSubmissionInFlight = (envId, scope = null) => {
  if (!envId) return false;
  const key = unconfirmedSubmissionStorageKey(envId, scope);
  const tokens = inFlightTokensByKey.get(key);
  return Boolean(tokens && tokens.size > 0);
};

export const resetUnconfirmedSubmissionStore = () => {
  memoryStore.clear();
  memoryOnlyKeys.clear();
  inFlightTokensByKey.clear();
  const storage = getSessionStorage();
  if (storage) {
    try {
      const keysToRemove = [];
      for (let index = 0; index < storage.length; index += 1) {
        const key = storage.key(index);
        if (key?.startsWith(`${STORAGE_PREFIX}:`)) {
          keysToRemove.push(key);
        }
      }
      keysToRemove.forEach((key) => storage.removeItem(key));
    } catch {
      // Ignore storage access errors.
    }
  }
  notifyListeners();
};
