// Key scopes. A key is either Full access (`scope: "full"`, the default: it
// acts as the person who made it) or Read-only (Observe) (`scope:
// "observe:read"`: it reads traces, runs and threads through the public query
// API and every other call refuses it). The server stores and enforces the
// scope (accounts/key_scopes.py). Pure.

/** The scope names a key can carry. */
export const KEY_SCOPES = Object.freeze(["full", "observe:read"]);

/** The Access choices of Create key, in order (Full access first). */
export const KEY_ACCESS = Object.freeze([
  Object.freeze({
    value: "full",
    label: "Full access",
    help: null,
  }),
  Object.freeze({
    value: "observe:read",
    label: "Read-only (Observe)",
    help: "Reads traces, runs and threads through the query API. Can't send data or change anything.",
  }),
]);

export const DEFAULT_KEY_ACCESS = KEY_ACCESS[0].value;

/** The create body: `{key_name}` plus `scope` only for a read-only key. */
export function createKeyBody(keyName, access = DEFAULT_KEY_ACCESS) {
  return {
    key_name: keyName,
    ...(access && access !== DEFAULT_KEY_ACCESS ? { scope: access } : {}),
  };
}

/** The Access column's words for a key's `scope` (absent = Full access). */
export function keyAccessLabel(scope) {
  if (!scope) return KEY_ACCESS[0].label;
  const match = KEY_ACCESS.find((a) => a.value === scope);
  return match ? match.label : String(scope);
}

/** The scope a key's "change access" action moves it to. */
export function otherKeyAccess(scope) {
  return scope === "observe:read" ? "full" : "observe:read";
}

/** Whether the Keys page shows key scopes: the server has them. */
export const keyScopesShown = () => true;
