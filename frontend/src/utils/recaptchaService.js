import { GOOGLE_SITE_KEY } from "src/config-global";

let recaptchaExecutor = null;
// Callbacks waiting for the executor to become available.
let waiters = [];

// How long to wait for the reCAPTCHA script to load and report ready.
export const RECAPTCHA_WAIT_MS = 8000;
// How long one grecaptcha.execute may take. Without a bound a call that never
// settles (for example a site key not registered for this domain) leaves the
// form spinning for ever.
export const RECAPTCHA_EXECUTE_TIMEOUT_MS = 8000;

// Why no token could be obtained. Constant values: they are sent to analytics.
export const RECAPTCHA_FAILURE = {
  loadFailed: "recaptcha_load_failed",
  executeFailed: "recaptcha_execute_failed",
  timeout: "recaptcha_timeout",
  siteKeyMissing: "recaptcha_site_key_missing",
};

class RecaptchaError extends Error {
  constructor(message, reason) {
    super(message);
    this.reason = reason;
  }
}

// The script did not load or never reported ready in time.
export class RecaptchaNotReadyError extends RecaptchaError {
  constructor() {
    super("recaptcha-not-ready", RECAPTCHA_FAILURE.loadFailed);
    this.name = "RecaptchaNotReadyError";
  }
}

// The script loaded but produced no token.
export class RecaptchaTokenError extends RecaptchaError {
  constructor(reason) {
    super(reason, reason);
    this.name = "RecaptchaTokenError";
  }
}

export const isRecaptchaError = (error) => error instanceof RecaptchaError;

// Imported on demand so this module, which the auth and socket code load
// early, does not pull analytics or logging into every test that mocks it.
const report = (reason, action) => {
  import("src/utils/Mixpanel")
    .then(({ Events, trackEvent }) =>
      trackEvent(Events.recaptchaTokenFailed, { reason, action }),
    )
    .catch(() => {});
  import("src/utils/logger")
    .then(({ default: logger }) =>
      logger.warn("reCAPTCHA token not obtained", { reason, action }),
    )
    .catch(() => {});
};

let siteKeyMissingReported = false;

export const setRecaptchaExecutor = (executorFn) => {
  recaptchaExecutor = executorFn;

  const pending = waiters;
  waiters = [];
  pending.forEach((notify) => notify());
};

// Resolves once the executor is available, or rejects after `timeoutMs`.
const waitForExecutor = (timeoutMs) =>
  new Promise((resolve, reject) => {
    if (recaptchaExecutor) {
      resolve();
      return;
    }

    let settled = false;

    const onReady = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve();
    };

    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      waiters = waiters.filter((w) => w !== onReady);
      reject(new RecaptchaNotReadyError());
    }, timeoutMs);

    waiters.push(onReady);
  });

// One grecaptcha.execute, bounded by `timeoutMs`. Resolves with a token or
// rejects with a RecaptchaTokenError.
const executeOnce = (action, timeoutMs) =>
  new Promise((resolve, reject) => {
    const timer = setTimeout(
      () => reject(new RecaptchaTokenError(RECAPTCHA_FAILURE.timeout)),
      timeoutMs,
    );
    Promise.resolve()
      .then(() => recaptchaExecutor(action))
      .then(
        (token) => {
          clearTimeout(timer);
          if (typeof token === "string" && token) resolve(token);
          else reject(new RecaptchaTokenError(RECAPTCHA_FAILURE.executeFailed));
        },
        () => {
          clearTimeout(timer);
          reject(new RecaptchaTokenError(RECAPTCHA_FAILURE.executeFailed));
        },
      );
  });

/**
 * A reCAPTCHA token for `action`.
 *
 * With no site key configured it returns "" and the request goes out without
 * a token: the backend decides whether that is acceptable (self-hosted skips
 * the check). That case is reported once per page so a deployment missing the
 * key is visible.
 *
 * Otherwise it never returns an empty token. It waits up to `timeoutMs` for
 * the script, then calls execute with a bound, retrying once if execute
 * fails outright. A hang is not retried: a second call would hang the same
 * way. Failures reject with an error whose `reason` is a RECAPTCHA_FAILURE
 * value, and are reported to analytics with that reason and the action.
 */
export const getRecaptchaToken = async (
  action,
  timeoutMs = RECAPTCHA_WAIT_MS,
  executeTimeoutMs = RECAPTCHA_EXECUTE_TIMEOUT_MS,
) => {
  if (!GOOGLE_SITE_KEY) {
    if (!siteKeyMissingReported) {
      siteKeyMissingReported = true;
      report(RECAPTCHA_FAILURE.siteKeyMissing, action);
    }
    return "";
  }
  try {
    await waitForExecutor(timeoutMs);
    try {
      return await executeOnce(action, executeTimeoutMs);
    } catch (error) {
      if (error.reason !== RECAPTCHA_FAILURE.executeFailed) throw error;
      return await executeOnce(action, executeTimeoutMs);
    }
  } catch (error) {
    report(error.reason || RECAPTCHA_FAILURE.executeFailed, action);
    throw error;
  }
};
