// The "Last used" chip on the log in page. A method is marked pending when
// the user starts it, and becomes "last used" only once a session starts,
// so a cancelled passkey or an abandoned Google redirect never counts.
// Stored in this browser only.
const LAST = "fagi.lastAuthMethod";
const PENDING = "fagi.pendingAuthMethod";

const safe = (fn) => {
  try {
    return fn();
  } catch {
    return null; // storage off: no chip
  }
};

export const markAuthMethodPending = (method) =>
  safe(() => localStorage.setItem(PENDING, method));

export const confirmPendingAuthMethod = () =>
  safe(() => {
    const method = localStorage.getItem(PENDING);
    if (!method) return;
    localStorage.setItem(LAST, method);
    localStorage.removeItem(PENDING);
  });

export const getLastAuthMethod = () => safe(() => localStorage.getItem(LAST));
