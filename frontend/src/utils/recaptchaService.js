import { GOOGLE_SITE_KEY } from "src/config-global";

let recaptchaExecutor = null;
// Callbacks waiting for the executor to become available.
let waiters = [];
// Tracks whether the previous token attempt timed out or failed to load the
// script, so a user retry actively replaces the script and tries the fallback
// host rather than waiting on a dead script tag.
let lastLoadFailed = false;
let recoveryInFlight = null;
// Increases whenever a recovery is started or abandoned. A recovery whose
// generation is no longer current stops without touching the DOM or the
// waiters, so a late script error from an earlier attempt cannot remove the
// script of the attempt that replaced it.
let recoveryGen = 0;

// Google's official reCAPTCHA hosts. `www.recaptcha.net` is allowlisted in CSP
// and succeeds when `www.google.com` is blocked or stripped by tracking
// prevention or corporate proxies.
export const RECAPTCHA_SCRIPT_HOSTS = [
  "https://www.google.com/recaptcha/api.js",
  "https://www.recaptcha.net/recaptcha/api.js",
];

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

const createWindowGrecaptchaExecutor = (siteKey) => {
  if (
    typeof window === "undefined" ||
    !siteKey ||
    typeof window.grecaptcha?.execute !== "function"
  ) {
    return null;
  }
  return (action) =>
    new Promise((resolve, reject) => {
      const invoke = () => {
        try {
          Promise.resolve(
            window.grecaptcha.execute(siteKey, { action }),
          ).then(resolve, reject);
        } catch (err) {
          reject(err);
        }
      };
      if (typeof window.grecaptcha?.ready === "function") {
        window.grecaptcha.ready(invoke);
      } else {
        invoke();
      }
    });
};

const getActiveExecutor = () =>
  recaptchaExecutor || createWindowGrecaptchaExecutor(GOOGLE_SITE_KEY);

const notifyWaiters = (error = null) => {
  const pending = waiters;
  waiters = [];
  pending.forEach((notify) => notify(error));
};

export const setRecaptchaExecutor = (executorFn) => {
  recaptchaExecutor = executorFn;
  if (executorFn) {
    lastLoadFailed = false;
    recoveryInFlight = null;
    notifyWaiters(null);
  }
};

const findRecaptchaScripts = () => {
  if (typeof document === "undefined") return [];
  return Array.from(
    document.querySelectorAll('script[src*="recaptcha/api.js"]'),
  );
};

const removeExistingRecaptchaScripts = () => {
  findRecaptchaScripts().forEach((el) => el.parentNode?.removeChild(el));
  if (
    typeof window !== "undefined" &&
    window.grecaptcha &&
    typeof window.grecaptcha.execute !== "function"
  ) {
    try {
      delete window.grecaptcha;
    } catch {
      window.grecaptcha = undefined;
    }
  }
};

const loadScriptHost = (hostUrl, siteKey) =>
  new Promise((resolve, reject) => {
    if (typeof document === "undefined" || !document.head) {
      reject(new RecaptchaNotReadyError());
      return;
    }
    const script = document.createElement("script");
    script.id = "google-recaptcha-v3";
    script.src = `${hostUrl}?render=${encodeURIComponent(siteKey)}`;
    script.async = true;
    script.defer = true;
    script.onload = () => {
      const registerIfReady = () => {
        const exec = createWindowGrecaptchaExecutor(siteKey);
        if (exec) {
          setRecaptchaExecutor(exec);
          resolve();
        } else {
          reject(new RecaptchaNotReadyError());
        }
      };
      if (typeof window?.grecaptcha?.ready === "function") {
        window.grecaptcha.ready(registerIfReady);
      } else {
        registerIfReady();
      }
    };
    script.onerror = () => {
      script.parentNode?.removeChild(script);
      reject(new RecaptchaNotReadyError());
    };
    document.head.appendChild(script);
  });

// Reloads the reCAPTCHA script, falling back from google.com to recaptcha.net
// when the primary host is blocked or fails. Never injects when no site key is
// configured.
const recoverRecaptchaScript = (startWithFallback = false) => {
  if (!GOOGLE_SITE_KEY || typeof document === "undefined") return null;
  if (getActiveExecutor()) return Promise.resolve();
  if (recoveryInFlight) return recoveryInFlight;

  const hosts = startWithFallback
    ? [RECAPTCHA_SCRIPT_HOSTS[1], RECAPTCHA_SCRIPT_HOSTS[0]]
    : RECAPTCHA_SCRIPT_HOSTS;

  recoveryGen += 1;
  const gen = recoveryGen;
  const isCurrent = () => gen === recoveryGen;

  recoveryInFlight = (async () => {
    for (let i = 0; i < hosts.length; i += 1) {
      if (!isCurrent() || getActiveExecutor()) return;
      removeExistingRecaptchaScripts();
      try {
        // eslint-disable-next-line no-await-in-loop
        await loadScriptHost(hosts[i], GOOGLE_SITE_KEY);
        return;
      } catch {
        // Try the next host; if all fail, notify waiters immediately so users
        // do not sit on a spinner until the full timeout expires.
      }
    }
    if (!isCurrent()) return;
    lastLoadFailed = true;
    recoveryInFlight = null;
    notifyWaiters(new RecaptchaNotReadyError());
  })();

  return recoveryInFlight;
};

// Preloads reCAPTCHA on demand without mounting the provider on every route.
// No-op when no site key is configured or a script/executor is already present.
export const preloadRecaptcha = () => {
  if (!GOOGLE_SITE_KEY || typeof document === "undefined") return;
  if (getActiveExecutor() || findRecaptchaScripts().length > 0) return;
  recoverRecaptchaScript(false);
};

// Resolves once the executor is available, or rejects after `timeoutMs` (or
// sooner if both reCAPTCHA hosts actively fail to load).
const waitForExecutor = (timeoutMs) =>
  new Promise((resolve, reject) => {
    if (getActiveExecutor()) {
      resolve();
      return;
    }

    let settled = false;
    let watchedScript = null;
    let onExistingError = null;

    const cleanup = () => {
      clearTimeout(timer);
      if (watchedScript && onExistingError) {
        watchedScript.removeEventListener("error", onExistingError);
      }
    };

    const onReady = (err) => {
      if (settled) return;
      settled = true;
      cleanup();
      if (err) reject(err);
      else resolve();
    };

    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      cleanup();
      waiters = waiters.filter((w) => w !== onReady);
      lastLoadFailed = true;
      recoveryGen += 1;
      recoveryInFlight = null;
      reject(new RecaptchaNotReadyError());
    }, timeoutMs);

    waiters.push(onReady);

    const existingScripts = findRecaptchaScripts();
    if (lastLoadFailed) {
      // Previous load failed or timed out: replace the script and try
      // recaptcha.net first so clicking "Try again" can actually recover.
      recoverRecaptchaScript(true);
    } else if (existingScripts.length === 0) {
      recoverRecaptchaScript(false);
    } else {
      // Watch the existing provider-injected script: if google.com errors
      // while we are waiting, switch to recaptcha.net immediately within the
      // same attempt.
      watchedScript = existingScripts[existingScripts.length - 1];
      onExistingError = () => {
        const wasFallback = watchedScript?.src?.includes("recaptcha.net");
        recoverRecaptchaScript(!wasFallback);
      };
      watchedScript.addEventListener("error", onExistingError, { once: true });
    }
  });

// One grecaptcha.execute, bounded by `timeoutMs`. Resolves with a token or
// rejects with a RecaptchaTokenError.
const executeOnce = (action, timeoutMs) =>
  new Promise((resolve, reject) => {
    const executor = getActiveExecutor();
    if (!executor) {
      reject(new RecaptchaNotReadyError());
      return;
    }
    const timer = setTimeout(
      () => reject(new RecaptchaTokenError(RECAPTCHA_FAILURE.timeout)),
      timeoutMs,
    );
    Promise.resolve()
      .then(() => executor(action))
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
 * the script (falling back to `recaptcha.net` if `google.com` fails, and
 * reloading the script on retries after a prior load failure), then calls
 * execute with a bound, retrying once if execute fails outright. A hang is not
 * retried: a second call would hang the same way. Failures reject with an error
 * whose `reason` is a RECAPTCHA_FAILURE value, and are reported to analytics
 * with that reason and the action.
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
