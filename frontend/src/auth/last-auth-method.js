// The "Last used" chip on the log in page. A method is marked pending when
// the user starts it, and becomes "last used" only once a session starts,
// so a cancelled passkey or an abandoned Google redirect never counts.
// Failed attempts clear it, and a pending mark older than the longest
// sign-in round trip is ignored, so an old attempt can't be promoted by a
// later, unrelated session. Stored in this browser only.
const LAST = "fagi.lastAuthMethod";
const PENDING = "fagi.pendingAuthMethod";
// Covers a slow SSO or OAuth round trip, including a two-factor step.
const PENDING_TTL_MS = 15 * 60 * 1000;

const safe = (fn) => {
  try {
    return fn();
  } catch {
    return null; // storage off or bad value: no chip
  }
};

export const markAuthMethodPending = (method) =>
  safe(() =>
    localStorage.setItem(PENDING, JSON.stringify({ method, at: Date.now() })),
  );

export const clearPendingAuthMethod = () =>
  safe(() => localStorage.removeItem(PENDING));

export const confirmPendingAuthMethod = () =>
  safe(() => {
    const raw = localStorage.getItem(PENDING);
    if (!raw) return;
    localStorage.removeItem(PENDING);
    const { method, at } = JSON.parse(raw);
    if (method && Date.now() - at <= PENDING_TTL_MS) {
      localStorage.setItem(LAST, method);
    }
  });

export const getLastAuthMethod = () => safe(() => localStorage.getItem(LAST));

// The methods that leave the app for a provider and come back by a redirect.
const PROVIDER_METHODS = ["google", "github", "microsoft", "sso"];

// Whether this browser started a provider sign-in that can still come back.
export const hasPendingProviderSignIn = () =>
  safe(() => {
    const { method, at } = JSON.parse(localStorage.getItem(PENDING));
    return (
      PROVIDER_METHODS.includes(method) && Date.now() - at <= PENDING_TTL_MS
    );
  }) === true;
