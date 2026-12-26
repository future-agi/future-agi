const DAY_MS = 24 * 60 * 60 * 1000;

/** "Request log retention (days)" of a privacy section, or null. */
export const enteredLogDays = (privacy) =>
  privacy?.retention?.request_log_days ??
  privacy?.retention?.requestLogDays ??
  null;

/**
 * The patch with the saved days in it. A save sends only what changed, and days that
 * were entered before the update delete nothing until somebody saves them again.
 */
export function withStartedLogDeletion(patch, savedPrivacy) {
  const camelCase = savedPrivacy?.retention?.requestLogDays !== undefined;
  return {
    ...patch,
    privacy: {
      ...patch.privacy,
      retention: {
        ...patch.privacy?.retention,
        request_log_days: enteredLogDays(savedPrivacy),
        ...(camelCase ? { requestLogDays: null } : {}),
      },
    },
  };
}

/**
 * The days and the oldest log when saving the patch deletes logs, else null.
 * `state` is the server's `log_retention`; without it the page asks to be safe.
 */
export function logDeletionToConfirm(patch, state, now = Date.now()) {
  const days = patch.privacy?.retention?.request_log_days;
  if (!days || state?.oldest_log_at === null) return null;
  const oldest = state?.oldest_log_at ?? null;
  if (oldest && Date.parse(oldest) >= now - days * DAY_MS) return null;
  return { days, oldest };
}
