import { useCallback, useSyncExternalStore } from "react";

// Share-link creates whose outcome no dialog observed, per resource. This
// lives outside any component: a drawer that unmounts its ShareDialog while
// a POST is in flight must not let a remount create again. An entry is
// `{ settledSeq: null }` while the write is in flight and `{ settledSeq: n }`
// once it settled unobserved; it clears only when a list read that started
// after the write settled succeeds (or the sending dialog saw the response).
const entries = new Map();
const listeners = new Set();
let sequence = 0;

const emit = () => listeners.forEach((listener) => listener());

export const createGuardKey = (resourceType, resourceId, projectId) =>
  projectId
    ? `${resourceType}|${resourceId}|${projectId}`
    : `${resourceType}|${resourceId}`;

// Orders reads against settled writes.
export const nextSequence = () => {
  sequence += 1;
  return sequence;
};

export function markCreatePending(key) {
  if (entries.get(key)?.settledSeq === null) return;
  entries.set(key, { settledSeq: null });
  emit();
}

// `observed`: the response reached the session that sent it.
export function markCreateSettled(key, observed) {
  if (observed) {
    if (!entries.delete(key)) return;
  } else {
    entries.set(key, { settledSeq: nextSequence() });
  }
  emit();
}

// A read that started at `startedSeq` succeeded.
export function noteReadSucceeded(key, startedSeq) {
  const entry = entries.get(key);
  if (entry && entry.settledSeq !== null && startedSeq > entry.settledSeq) {
    entries.delete(key);
    emit();
  }
}

export const getUncertainCreate = (key) => entries.get(key) || null;

const subscribe = (listener) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};

export function useUncertainCreate(key) {
  const read = useCallback(() => getUncertainCreate(key), [key]);
  return useSyncExternalStore(subscribe, read, read);
}

// Test isolation only.
export function resetCreateGuard() {
  entries.clear();
  sequence = 0;
  emit();
}
