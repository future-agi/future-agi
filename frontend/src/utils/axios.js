import axios, { AxiosHeaders } from "axios";
import { WORKSPACE_UNAVAILABLE_EVENT } from "src/contexts/workspaceUnavailableEvent";
import {
  claimWorkspaceRefusal,
  WORKSPACE_RECOVERY_HANDLED,
} from "src/contexts/workspaceRefusalHold";
import { enqueueSnackbar } from "notistack";
import {
  addToQueue,
  clearTokens,
  getIsRefreshing,
  getRememberMe,
  hasRefreshCredential,
  processQueue,
  refreshTokenRequest,
  setIsRefreshing,
  setSession,
} from "src/auth/context/jwt/utils";
import {
  TOKEN_TRANSPORT_CODE,
  TOKEN_TRANSPORT_COOKIE,
  TOKEN_TRANSPORT_HEADER,
} from "src/auth/context/jwt/refresh-credential";
import { isTransientRefreshError } from "src/auth/context/jwt/refresh-error";
import { HOST_API } from "src/config-global";
import { apiPath, uncontractedApiPath } from "src/api/contracts/api-surface";
import {
  checkRequestContract,
  checkResponseContract,
} from "src/api/contracts/openapi-contract-lazy";
import { findReadQueryPostTemplate } from "src/api/contracts/read-query-routes";
import { resetPostHogUser } from "./PostHog/posthog";
import { API_ERROR_STARTED_AT, trackApiError } from "./apiErrorEvent";
import logger from "./logger";
import { isBlob, readJsonBlob } from "./apiError";
import { RESPONSE_CODES } from "./constants";
import { retryAfterSeconds } from "./retryAfter";
import { parseRefusal, refusalMessage } from "./refusal";
import { SS_KEY_ORG_ID, SS_KEY_WORKSPACE_ID } from "./sessionKeys";
import { OLD_API_REAUTH_CODE } from "./omega-old-api";

// ----------------------------------------------------------------------
//
const axiosInstance = axios.create({
  baseURL: HOST_API,
  // No global timeout: it would cap legitimately long-running calls (e.g. blob
  // exports) on this shared instance. Individual calls that need a deadline
  // can pass their own `timeout`.
});
const MAX_PICKER_GET_URL_LENGTH = 8192;
// Shared with queryErrorHandler without a dependency on the Axios client.
const AXIOS_ERROR_REQUEST = Symbol.for("futureagi.axios.errorRequest");
// The request path relative to the configured API base (`/api` on a
// single-origin deploy), so endpoint provenance reads the same everywhere.
const apiRelativePath = (path) => {
  try {
    const base = new URL(
      HOST_API || "/",
      window.location.href,
    ).pathname.replace(/\/+$/, "");
    return base && path.startsWith(`${base}/`) ? path.slice(base.length) : path;
  } catch {
    return path;
  }
};

/**
 * Only source-declared read aliases use POST; unrelated reads remain GET.
 * @param {string} url
 * @param {import("axios").AxiosRequestConfig} [config]
 */
export const readQuery = (url, { params = {}, ...config } = {}) => {
  const template = findReadQueryPostTemplate(url);
  if (!template) {
    return axiosInstance.get(url, { params, ...config });
  }
  if (config.data !== undefined)
    throw new Error("Read query body is owned by params.");
  const [path, search = ""] = url.split("?");
  const data = Object.fromEntries(
    Object.entries(params).filter(([, value]) => value != null),
  );
  for (const [key, value] of new URLSearchParams(search)) {
    if (Object.hasOwn(data, key))
      throw new Error("Duplicate read query parameter.");
    data[key] = value;
  }
  // Older backends expose these picker reads through GET only.
  const supportsLegacyGet = [
    "/tracer/dashboard/metrics/",
    "/tracer/dashboard/filter_values/",
  ].includes(template);
  if (!supportsLegacyGet) {
    return axiosInstance.post(path, data, config);
  }
  const getOn405 = (postError) => {
    // Keep the legacy picker's wire URL and its length check in sync. Axios
    // 1.5 left brackets literal (including the [] on repeated parameters).
    const getConfig = {
      paramsSerializer: {
        encode: (value) =>
          encodeURIComponent(value)
            .replace(/%3A/gi, ":")
            .replace(/%24/gi, "$")
            .replace(/%2C/gi, ",")
            .replace(/%20/g, "+")
            .replace(/%5B/gi, "[")
            .replace(/%5D/gi, "]"),
      },
      ...config,
      params: data,
    };
    if (
      axiosInstance.getUri({ ...getConfig, url: path }).length >
      MAX_PICKER_GET_URL_LENGTH
    ) {
      reportApiError(postError);
      throw new Error(
        "This picker request is too large for legacy GET compatibility. Upgrade the backend or reduce the selected projects and filters.",
      );
    }
    return axiosInstance.get(path, getConfig);
  };
  return axiosInstance.post(path, data, {
    ...config,
    _readQueryGetOn405: getOn405,
  });
};

const avoidRedirect = [
  "/auth/jwt/register",
  "/auth/jwt/login",
  "/auth/jwt/forget-password",
  "/auth/jwt/invitation/accept/",
  "/auth/jwt/invitation/accept-existing/",
  "/auth/jwt/invitation/set-password/",
  "/auth/jwt/verify/",
  "/auth/jwt/unlock-account",
  "/mcp/authorize",
  "/auth/jwt/two-factor",
  "/auth/jwt/org-removed",
  "/shared/",
];

// Opens the login page once a session has ended. The emailed sign-in unlock
// page is for a signed-out visitor and holds a one-time link, so it stays open.
const openLogin = () => {
  if (window.location.pathname.startsWith("/auth/jwt/unlock-account")) return;
  window.location.href = "/auth/jwt/login";
};

// The backend's code for an organization or workspace, named by a request,
// that this user cannot use (futureagi/accounts/services/scope_selection.py).
const SELECTION_UNAVAILABLE_CODE = "tenant_selection_unavailable";

// The backend's code for a member below organization Admin who has no seat in
// any workspace of the active organization (futureagi/accounts/no_workspace_access.py).
const NO_WORKSPACE_ACCESS_CODE = "no_workspace_access";
export const NO_WORKSPACE_ACCESS_EVENT = "no-workspace-access";

// A waitlisted account gets 403 code=waitlisted from gated endpoints. Send the
// tab to the waitlist screen once; the hard load re-reads user-info.
const WAITLIST_PATH = "/auth/jwt/waitlist";
const WAITLIST_SAFE_PATHS = [WAITLIST_PATH, "/auth/jwt/setup-org"];
const WAITLIST_REDIRECT_KEY = "fai_waitlist_redirect_at"; // loop breaker only, never a gate
const WAITLIST_REDIRECT_COOLDOWN_MS = 10_000;
let waitlistRedirecting = false;

function sendToWaitlist() {
  const { pathname } = window.location;
  if (waitlistRedirecting || WAITLIST_SAFE_PATHS.includes(pathname)) return;
  try {
    const last = Number(sessionStorage.getItem(WAITLIST_REDIRECT_KEY) || 0);
    if (Date.now() - last < WAITLIST_REDIRECT_COOLDOWN_MS) return;
    sessionStorage.setItem(WAITLIST_REDIRECT_KEY, String(Date.now()));
  } catch {
    // Storage blocked: still redirect at most once per page load.
  }
  waitlistRedirecting = true;
  window.location.replace(WAITLIST_PATH);
}

// True right after a 403 `waitlisted` sent the tab to the waitlist screen.
export const sentToWaitlistRecently = () => {
  try {
    const last = Number(sessionStorage.getItem(WAITLIST_REDIRECT_KEY) || 0);
    return Date.now() - last < WAITLIST_REDIRECT_COOLDOWN_MS;
  } catch {
    return false;
  }
};

const usesContextCredential = (config) =>
  /^Context(?:\s|$)/i.test(
    String(AxiosHeaders.from(config?.headers).get("Authorization") ?? ""),
  );

// The calls that start, renew or end a browser session. They ask the API to
// keep the refresh token in its HttpOnly cookie instead of the JSON body, and
// send cookies so the API can set, read and clear it.
const COOKIE_TOKEN_TRANSPORT_PATHS = [
  "/accounts/token/",
  "/accounts/token/refresh/",
  "/accounts/logout/",
  "/accounts/signup/",
  "/accounts/change-password/",
  "/accounts/passkey/authenticate/verify/",
  "/accounts/2fa/verify/totp/",
  "/accounts/2fa/verify/recovery/",
  "/accounts/2fa/verify/passkey/",
];
const COOKIE_TOKEN_TRANSPORT_PREFIXES = ["/accounts/accept-invitation/"];

const OMEGA_SESSION_EXCHANGE_PATH = "/accounts/omega/session-exchange";
// Refusals of a session that still works on every other page. This API sends
// support_session with 403, which ends no session here.
const LIVE_SESSION_REFUSALS = new Set(["support_session", OLD_API_REAUTH_CODE]);

const requestPathname = (config) => {
  try {
    return new URL(String(config?.url ?? ""), "http://relative.invalid")
      .pathname;
  } catch {
    return "";
  }
};

const isOmegaRefusingLiveSession = (error) => {
  if (error?.response?.status !== RESPONSE_CODES.UNAUTHORIZED) return false;
  if (!LIVE_SESSION_REFUSALS.has(error?.response?.data?.code)) return false;
  const path = requestPathname(error?.config).replace(/\/+$/, "");
  return path.endsWith(OMEGA_SESSION_EXCHANGE_PATH);
};

export const usesCookieTokenTransport = (config) => {
  if (String(config?.method ?? "get").toLowerCase() !== "post") return false;
  const path = requestPathname(config);
  if (!path) return false;
  return (
    COOKIE_TOKEN_TRANSPORT_PATHS.some((suffix) => path.endsWith(suffix)) ||
    COOKIE_TOKEN_TRANSPORT_PREFIXES.some((prefix) => path.includes(prefix))
  );
};

// This app counts simulation credits in $1.00. The API counts in $0.01 credits,
// both ways, for a caller that does not say so
// (futureagi/simulate/services/run_limit_unit.py), so every simulation call says
// it, reads included.
export const CREDIT_UNIT_HEADER = "X-FI-Credit-Unit";
const DOLLAR_CREDIT_UNIT = "usd_1";
const readsSimulationCredits = (config) =>
  requestPathname(config).includes("/simulate/");

// Reports a request's final failure to analytics (src/utils/apiErrorEvent.js).
// Called once per request, where the interceptor gives up on it; a retry
// reports its own outcome. Analytics never replaces the caller's error.
const reportApiError = (error) => {
  try {
    trackApiError(error);
  } catch {
    // Ignored: the request's own error is what the caller receives.
  }
};

// The calls that start a Google, GitHub, Microsoft or SAML sign-in.
const PROVIDER_SIGN_IN_PATHS = ["/saml2_auth/login/", "/saml2_auth/idp-login/"];

export const startsProviderSignIn = (config) => {
  if (String(config?.method ?? "get").toLowerCase() !== "get") return false;
  const path = requestPathname(config);
  return PROVIDER_SIGN_IN_PATHS.some((suffix) => path.endsWith(suffix));
};
axiosInstance.interceptors.request.use((config) => {
  // Start time for the error event's duration. A retried request keeps the
  // first attempt's start, so the duration includes a token refresh.
  if (!Number.isFinite(config[API_ERROR_STARTED_AT])) {
    config[API_ERROR_STARTED_AT] = performance.now();
  }
  if (readsSimulationCredits(config)) {
    config.headers = AxiosHeaders.from(config.headers).set(
      CREDIT_UNIT_HEADER,
      DOLLAR_CREDIT_UNIT,
    );
  }
  if (usesCookieTokenTransport(config)) {
    config.headers = AxiosHeaders.from(config.headers).set(
      TOKEN_TRANSPORT_HEADER,
      TOKEN_TRANSPORT_COOKIE,
    );
    config.withCredentials = true;
  }
  if (startsProviderSignIn(config)) {
    // A header, not a query parameter: the API refuses unknown parameters, and
    // releases before one-time codes already accept this header cross-origin.
    config.headers = AxiosHeaders.from(config.headers).set(
      TOKEN_TRANSPORT_HEADER,
      TOKEN_TRANSPORT_CODE,
    );
  }
  if (usesContextCredential(config)) {
    const headers = AxiosHeaders.from(config.headers);
    if (headers.has("X-Api-Key") || headers.has("X-Secret-Key")) {
      throw new Error(
        "Context credentials cannot be combined with API/secret headers.",
      );
    }
  }
  return checkRequestContract(config);
});

axiosInstance.interceptors.response.use(
  (res) => {
    return checkResponseContract(res);
  },
  async (error) => {
    // Checked on the raw response, before a strict contract check can reject.
    const waitlisted =
      !usesContextCredential(error?.config) &&
      error?.response?.status === RESPONSE_CODES.FORBIDDEN &&
      error?.response?.data?.code === "waitlisted";
    if (waitlisted) sendToWaitlist();

    if (error?.response) {
      try {
        error.response = await checkResponseContract(error.response);
      } catch (contractError) {
        return Promise.reject(contractError);
      }
      // A failed `responseType: "blob"` request (an export or a download) has
      // its JSON error body as a Blob. Read it here, so the codes checked below
      // and the caller see the same body as for any other request.
      if (isBlob(error.response.data)) {
        error.response = {
          ...error.response,
          data: (await readJsonBlob(error.response.data)) ?? {},
        };
      }
    }

    // An expired/revoked isolated credential must never retry as the browser's
    // human JWT, refresh that session, or log the human out as a side effect.
    if (usesContextCredential(error?.config)) return Promise.reject(error);

    // The gateway's operator credential failed, not the user's FA session.
    // Keep the original error/response for the caller's administrator remedy,
    // before either shared-link recovery or session refresh can mutate state.
    if (
      error?.response?.status === RESPONSE_CODES.UNAUTHORIZED &&
      error?.response?.data?.code === "gateway_request_rejected"
    ) {
      return Promise.reject(error);
    }

    const currentPath = window.location.href;
    const avoid = avoidRedirect.some((item) => currentPath.includes(item));
    const originalRequest = error?.config;
    const status = error?.response?.status;
    const url = error.config?.url;
    const isWorkspaceUnavailable =
      error?.response?.data?.code === "workspace_unavailable";
    if (isWorkspaceUnavailable) {
      const headers = originalRequest?.headers;
      window.dispatchEvent(
        new CustomEvent(WORKSPACE_UNAVAILABLE_EVENT, {
          detail: {
            // Only the create request's own typed 403 may claim its draft.
            submissionId:
              status === RESPONSE_CODES.FORBIDDEN
                ? originalRequest?.falconSubmissionId
                : undefined,
            workspaceId:
              headers?.get?.("X-Workspace-Id") ?? headers?.["X-Workspace-Id"],
            organizationId:
              headers?.get?.("X-Organization-Id") ??
              headers?.["X-Organization-Id"],
          },
        }),
      );
    }
    const authEndpoints = [
      "/accounts/user-info/",
      "/accounts/token/",
      "/accounts/logout/",
    ];

    // Handle 403 with 2fa_required code — org enforcement
    if (
      status === RESPONSE_CODES.FORBIDDEN &&
      error?.response?.data?.code === "2fa_required"
    ) {
      window.dispatchEvent(
        new CustomEvent("2fa-enforcement-block", {
          detail: error.response.data,
        }),
      );
    }

    // Handle 403 with no_workspace_access code — user has no workspace seat
    if (
      status === RESPONSE_CODES.FORBIDDEN &&
      error?.response?.data?.code === NO_WORKSPACE_ACCESS_CODE
    ) {
      window.dispatchEvent(
        new CustomEvent(NO_WORKSPACE_ACCESS_EVENT, {
          detail: error.response.data,
        }),
      );
    }

    // Handle 403 with no_active_organization — the account has no active
    // organization membership (for example, an administrator removed it
    // while this tab was open). Requests that need an organization answer
    // this way, so open the org-removed screen, which offers creating or
    // joining an organization, instead of an error on every panel.
    if (
      status === RESPONSE_CODES.FORBIDDEN &&
      error?.response?.data?.code === "no_active_organization" &&
      !avoid
    ) {
      window.location.href = "/auth/jwt/org-removed";
    }

    // Handle 402 Payment Required — EE feature unavailable on OSS. Surface
    // the backend-provided message via the shared snackbar so every EE
    // endpoint gets consistent UX without each caller having to handle it.
    if (
      status === RESPONSE_CODES.PAYMENT_REQUIRED &&
      !error?.config?.upgradeRefusalHandled &&
      error?.response?.data?.upgrade_required
    ) {
      const upgradeRefusal = parseRefusal(error);
      const upgradeError = error.response.data.error;
      if (upgradeRefusal) {
        enqueueSnackbar(refusalMessage(upgradeRefusal), { variant: "info" });
      } else {
        enqueueSnackbar(
          (typeof upgradeError === "string"
            ? upgradeError
            : typeof upgradeError?.message === "string"
              ? upgradeError.message
              : "") || "Not available on OSS. Upgrade your plan.",
          { variant: "error" },
        );
      }
    }

    // A signed-out viewer of a shared link has no session to refresh or end:
    // let the page show its own "Sign in required" screen.
    const signedOutOnSharedLink =
      window.location.pathname.startsWith("/shared/") &&
      (!getRememberMe() || !hasRefreshCredential());

    // A dead session token on a shared link (nothing to refresh it with)
    // turns even a public link into a 401. Drop the session and ask once
    // more without it; a restricted link then answers 401 on its own.
    if (
      status === RESPONSE_CODES.UNAUTHORIZED &&
      signedOutOnSharedLink &&
      originalRequest?.headers?.Authorization &&
      !originalRequest._sharedRetry
    ) {
      setSession(null);
      clearTokens();
      originalRequest._sharedRetry = true;
      delete originalRequest.headers.Authorization;
      return axiosInstance(originalRequest);
    }

    // A 401 of the Omega session exchange means that this session is over, as
    // everywhere else, except for the codes that refuse a live one: those
    // neither refresh nor sign the tab out.
    const omegaRefusesLiveSession = isOmegaRefusingLiveSession(error);

    // Handle 401 and try refresh
    if (
      status === RESPONSE_CODES.UNAUTHORIZED &&
      url !== endpoints.auth.refreshToken &&
      // Signing out has cleared this tab already and opens the sign-in page
      // itself, with the way back.
      url !== endpoints.auth.logout &&
      !originalRequest?._retry &&
      !signedOutOnSharedLink &&
      !omegaRefusesLiveSession
    ) {
      const canRefresh = hasRefreshCredential();
      const rememberMe = getRememberMe();

      // 🚫 No refresh token or remember me: force logout
      if (!rememberMe || !canRefresh) {
        reportApiError(error);
        setSession(null);
        resetPostHogUser();
        clearTokens();
        openLogin();
        return Promise.reject(error);
      }

      originalRequest._retry = true;

      // 🛑 Already refreshing: queue this request
      if (getIsRefreshing()) {
        return new Promise((resolve, reject) => {
          addToQueue({ resolve, reject });
        }).then(
          (token) => {
            originalRequest.headers.Authorization = `Bearer ${token}`;
            return axiosInstance(originalRequest);
          },
          (refreshError) => {
            // The refresh this request waited for failed: its 401 is final.
            reportApiError(error);
            return Promise.reject(refreshError);
          },
        );
      }

      // ✅ Set refreshing flag immediately to block duplicates
      setIsRefreshing(true);

      try {
        const refreshGeneration = localStorage.getItem("fai_auth_generation");
        const res = await refreshTokenRequest();
        const newAccessToken = res.data?.access;

        if (!newAccessToken) throw new Error("No access token returned");

        if (refreshGeneration !== localStorage.getItem("fai_auth_generation")) {
          const sessionReplaced = new Error("session replaced");
          processQueue(sessionReplaced, null);
          window.location.replace("/dashboard/develop");
          throw sessionReplaced;
        }

        // 🪪 Save new token in storage + axios headers
        // The tab's selection comes from sessionStorage only. A request's own
        // organization header, such as an organization switch's destination,
        // never becomes the default: the switch may still be turned away.
        setSession(newAccessToken);

        // 🔄 Re-apply per-tab headers from sessionStorage (survives refresh)
        const wsId = sessionStorage.getItem(SS_KEY_WORKSPACE_ID);
        if (wsId) {
          axiosInstance.defaults.headers.common["X-Workspace-Id"] = wsId;
        }
        const orgId = sessionStorage.getItem(SS_KEY_ORG_ID);
        if (orgId) {
          axiosInstance.defaults.headers.common["X-Organization-Id"] = orgId;
        } else {
          delete axiosInstance.defaults.headers.common["X-Organization-Id"];
        }

        // 🧠 Process queued requests
        processQueue(null, newAccessToken);

        // 🔁 Retry original failed request with new token
        originalRequest.headers.Authorization = `Bearer ${newAccessToken}`;
        return axiosInstance(originalRequest);
      } catch (err) {
        // No retry follows: the original 401 is this request's final error.
        reportApiError(error);
        if (err?.message === "session replaced") {
          return Promise.reject(err);
        }
        processQueue(err, null);
        // A failed refresh request is not necessarily a refused credential.
        if (isTransientRefreshError(err)) return Promise.reject(err);
        setSession(null);
        resetPostHogUser();
        clearTokens();

        // Check if the user was deactivated and pass message to login page
        const errorMessage = err?.response?.data?.detail || err?.message || "";
        const isDeactivated =
          errorMessage.toLowerCase().includes("deactivated") ||
          errorMessage.toLowerCase().includes("inactive");
        if (isDeactivated) {
          sessionStorage.setItem(
            "auth_error",
            "Your account has been deactivated. Please contact your administrator.",
          );
        }

        openLogin();
        return Promise.reject(err);
      } finally {
        setIsRefreshing(false); // 🧼 Always reset
      }
    }

    // Only logout for authentication-related errors
    // No need to check for 401 here as the above refresh block handles it
    // a 403 (forbidden) error specifically from authentication endpoints

    // On user-info this code refuses the tab's saved organization or
    // workspace, not the session: the user stays signed in, and the start-up
    // read (src/auth/bootstrap-current-user.js) forgets that selection and
    // asks again without it.
    const refusesOnlyTabSelection =
      url?.includes("/accounts/user-info/") &&
      error?.response?.data?.code === SELECTION_UNAVAILABLE_CODE;

    // A member with no workspace seat stays signed in so the dashboard can
    // render the workspace-access state instead of looping back to login.
    const refusesNoWorkspaceAccess =
      error?.response?.data?.code === NO_WORKSPACE_ACCESS_CODE;

    const isAuthError =
      !waitlisted &&
      status === RESPONSE_CODES.FORBIDDEN &&
      authEndpoints.some((endpoint) => url?.includes(endpoint)) &&
      !isWorkspaceUnavailable &&
      !refusesOnlyTabSelection &&
      !refusesNoWorkspaceAccess;

    // Log the error for debugging (but don't log out for non-auth errors)
    if (
      status >= RESPONSE_CODES.BAD_REQUEST &&
      status !== RESPONSE_CODES.UNAUTHORIZED
    ) {
      logger.debug("API Error:", {
        status: status,
        url: url,
        isAuthError,
        willLogout: isAuthError && !avoid,
        avoidReason: avoid ? "On auth page" : null,
      });
    }

    if (isAuthError && !avoid) {
      logger.warn("Authentication error detected, logging out user");
      setSession(null);
      resetPostHogUser();
      clearTokens();
      window.location.href = "/auth/jwt/login";
    }

    if (
      status === 405 &&
      typeof originalRequest?._readQueryGetOn405 === "function"
    ) {
      return originalRequest._readQueryGetOn405(error);
    }

    const errData = (error.response && error.response.data) || {
      // Request interceptors (including the development OpenAPI guard) fail
      // before Axios has a response. Preserve their actual explanation rather
      // than replacing it with a generic error that cannot be diagnosed.
      message: error?.message || "Something went wrong",
    };

    const customError = {
      // Spreading a text body (a proxy's HTML page) would add one key per
      // character.
      ...(typeof errData === "object" && errData),
      statusCode: error.response?.status,
      // Keep Axios' transport classification without overwriting a semantic
      // API error code from the response body (for example snapshot_changed).
      transportCode:
        error.code ||
        (!error.response && error.request ? "ERR_NETWORK" : undefined),
      // Only browser-readable transport metadata, never body-supplied headers
      // or the full request config (which can contain credentials).
      ...(error.response?.headers?.["x-request-id"] !== undefined && {
        responseHeaders: {
          "x-request-id": error.response.headers["x-request-id"],
        },
      }),
      // Preserve only the validated admission wait, not all response headers.
      ...(status === 429 && {
        retryAfterSeconds: retryAfterSeconds(
          error.response?.headers?.get?.("retry-after") ??
            error.response?.headers?.["retry-after"] ??
            error.response?.headers?.["Retry-After"],
        ),
      }),
    };
    if (isWorkspaceUnavailable && claimWorkspaceRefusal(errData)) {
      customError.handledBy = WORKSPACE_RECOVERY_HANDLED;
    } else {
      delete customError.handledBy;
    }

    if (status === RESPONSE_CODES.BAD_REQUEST && url) {
      try {
        const requestUrl = axiosInstance.getUri({
          ...originalRequest,
          params: null,
        });
        Object.defineProperty(customError, AXIOS_ERROR_REQUEST, {
          value: {
            method: originalRequest.method,
            path: apiRelativePath(
              new URL(requestUrl, window.location.href).pathname,
            ),
          },
        });
      } catch {
        // If the path can't be established, preserve the original rejection.
      }
    }

    reportApiError(error);
    return Promise.reject(customError);
  },
);

export default axiosInstance;

// ----------------------------------------------------------------------

export const fetcher = async (args) => {
  const [url, config] = Array.isArray(args) ? args : [args];

  const res = await axiosInstance.get(url, { ...config });

  return res.data;
};

export const fetchWithPost = async (args) => {
  const [url, config] = Array.isArray(args) ? args : [args];

  const res = await axiosInstance.post(url, { ...config });

  return res.data;
  // return response.json();
};

// ----------------------------------------------------------------------

const withQuery = (path, params) => {
  const searchParams = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null) {
      searchParams.set(key, String(value));
    }
  });
  const queryString = searchParams.toString();
  return queryString ? `${path}?${queryString}` : path;
};

export const endpoints = {
  getStarted: {
    getTabs: apiPath("/accounts/first-checks/"),
  },
  overview: {
    dashboardSummary: apiPath("/model-hub/overview/"),
  },
  keys: {
    keys: apiPath("/accounts/keys/"),
    getKeys: apiPath("/accounts/key/get_secret_keys/"),
    enableKey: apiPath("/accounts/key/enable_key/"),
    disablekey: apiPath("/accounts/key/disable_key/"),
    deleteKey: apiPath("/accounts/key/delete_secret_key/"),
    generateSecretKey: apiPath("/accounts/key/generate_secret_key/"),
  },
  rlTraining: {
    support: (environmentId) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/support/", {
        environment_id: environmentId,
      }),
    runs: (environmentId) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/runs/", {
        environment_id: environmentId,
      }),
    run: (environmentId, runRef) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/runs/{run_ref}/", {
        environment_id: environmentId,
        run_ref: runRef,
      }),
    runLogs: (environmentId, runRef) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/runs/{run_ref}/logs/", {
        environment_id: environmentId,
        run_ref: runRef,
      }),
    scenarios: (environmentId) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/scenarios/", {
        environment_id: environmentId,
      }),
    passRules: (environmentId) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/pass-rules/", {
        environment_id: environmentId,
      }),
    attempts: (environmentId) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/attempts/", {
        environment_id: environmentId,
      }),
    attempt: (environmentId, attemptRef) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/attempts/{attempt_ref}/", {
        environment_id: environmentId,
        attempt_ref: attemptRef,
      }),
    attemptLog: (environmentId, attemptRef) =>
      apiPath(
        "/simulate/api/rl-ui/{environment_id}/attempts/{attempt_ref}/log/",
        { environment_id: environmentId, attempt_ref: attemptRef },
      ),
    compare: (environmentId) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/compare/", {
        environment_id: environmentId,
      }),
    locks: (environmentId) =>
      apiPath("/simulate/api/rl-ui/{environment_id}/locks/", {
        environment_id: environmentId,
      }),
    workspaceRuns: apiPath("/simulate/api/rl-ui/workspace/runs/"),
    deleteWorkspaceRuns: apiPath("/simulate/api/rl-ui/workspace/runs/delete/"),
  },
  rlTrainingReady: {
    support: (suite_release_id) =>
      apiPath("/simulate/api/rl-ui/ready/{suite_release_id}/support/", {
        suite_release_id,
      }),
    runs: (suite_release_id) =>
      apiPath("/simulate/api/rl-ui/ready/{suite_release_id}/runs/", {
        suite_release_id,
      }),
    run: (suite_release_id, run_ref) =>
      apiPath("/simulate/api/rl-ui/ready/{suite_release_id}/runs/{run_ref}/", {
        suite_release_id,
        run_ref,
      }),
    runLogs: (suite_release_id, run_ref) =>
      apiPath(
        "/simulate/api/rl-ui/ready/{suite_release_id}/runs/{run_ref}/logs/",
        { suite_release_id, run_ref },
      ),
    scenarios: (suite_release_id) =>
      apiPath("/simulate/api/rl-ui/ready/{suite_release_id}/scenarios/", {
        suite_release_id,
      }),
    passRules: (suite_release_id) =>
      apiPath("/simulate/api/rl-ui/ready/{suite_release_id}/pass-rules/", {
        suite_release_id,
      }),
    attempts: (suite_release_id) =>
      apiPath("/simulate/api/rl-ui/ready/{suite_release_id}/attempts/", {
        suite_release_id,
      }),
    attempt: (suite_release_id, attempt_ref) =>
      apiPath(
        "/simulate/api/rl-ui/ready/{suite_release_id}/attempts/{attempt_ref}/",
        { suite_release_id, attempt_ref },
      ),
    attemptLog: (suite_release_id, attempt_ref) =>
      apiPath(
        "/simulate/api/rl-ui/ready/{suite_release_id}/attempts/{attempt_ref}/log/",
        { suite_release_id, attempt_ref },
      ),
    compare: (suite_release_id) =>
      apiPath("/simulate/api/rl-ui/ready/{suite_release_id}/compare/", {
        suite_release_id,
      }),
  },
  accounts: {
    clients: apiPath("/accounts/clients/"),
  },
  workspaceConfig: {
    state: apiPath("/workspace-config/state/"),
    plans: apiPath("/workspace-config/plans/"),
    planDetail: (ref) => apiPath("/workspace-config/plans/{ref}/", { ref }),
    planApply: (ref) =>
      apiPath("/workspace-config/plans/{ref}/apply/", { ref }),
    planRollback: (ref) =>
      apiPath("/workspace-config/plans/{ref}/rollback/", { ref }),
  },
  auth: {
    me: apiPath("/accounts/user-info/"),
    login: apiPath("/accounts/token/"),
    register: apiPath("/accounts/signup/"),
    user_onboarding_info: apiPath("/accounts/onboarding/"),
    waitlistStatus: apiPath("/accounts/waitlist/"),
    waitlistPost: apiPath("/accounts/waitlist/post/"),
    passwordResetInitiate: apiPath("/accounts/password-reset-initiate/"),
    changePassword: apiPath("/accounts/change-password/"),
    passwordReset: (uidb64, token) =>
      apiPath("/accounts/password-reset-confirm/{uidb64}/{token}/", {
        uidb64,
        token,
      }),
    service: (provider, onboardingToken, { selectAccount = false } = {}) =>
      withQuery(apiPath("/saml2_auth/login/"), {
        provider,
        onboarding_token: onboardingToken || undefined,
        select_account: selectAccount ? "true" : undefined,
      }),
    create_org: apiPath("/accounts/team/users/"),
    ssoLogin: (email) =>
      withQuery(apiPath("/saml2_auth/idp-login/"), { email }),
    ssoProviders: apiPath("/saml2_auth/idp-uploads/"),
    logout: apiPath("/accounts/logout/"),
    refreshToken: apiPath("/accounts/token/refresh/"),
    handoffRedeem: apiPath("/accounts/handoff/redeem/"),
    awsSignUp: apiPath("/accounts/aws-marketplace/signup/"),
    awsLaunchClaim: apiPath("/accounts/aws-marketplace/launch-claim/"),
    gcpSignUp: apiPath("/accounts/gcp-marketplace/signup/"),
    config: apiPath("/accounts/config/"),
    createOrganization: apiPath("/accounts/organizations/create/"),
  },
  workspace: {
    getMembers: (workspace_id) =>
      apiPath("/accounts/workspaces/{workspace_id}/members/", {
        workspace_id: workspace_id,
      }),
    userList: apiPath("/accounts/user/list/"),
    workspaceList: apiPath("/accounts/workspace/list/"),
    updateRole: apiPath("/accounts/user/role/update/"),
    resendInvite: apiPath("/accounts/user/resend-invite/"),
    deleteUser: apiPath("/accounts/user/delete/"),
    workspaceInvite: apiPath("/accounts/workspace/invite/"),
    deactivate: apiPath("/accounts/user/deactivate/"),
    removeUserFromWrokspace: (workspace_id, member_id) =>
      apiPath("/accounts/workspaces/{workspace_id}/members/{member_id}/", {
        workspace_id: workspace_id,
        member_id: member_id,
      }),
    workspaceUpdate: (workspace_id) =>
      apiPath("/accounts/workspaces/{workspace_id}/", {
        workspace_id: workspace_id,
      }),
  },
  // New RBAC endpoints (Phase 2)
  rbac: {
    inviteCreate: apiPath("/accounts/organization/invite/"),
    inviteResend: apiPath("/accounts/organization/invite/resend/"),
    inviteCancel: apiPath("/accounts/organization/invite/cancel/"),
    memberList: apiPath("/accounts/organization/members/"),
    memberRoleUpdate: apiPath("/accounts/organization/members/role/"),
    memberRemove: apiPath("/accounts/organization/members/remove/"),
    memberReactivate: apiPath("/accounts/organization/members/reactivate/"),
    workspaceMemberList: (wsId) =>
      apiPath("/accounts/workspace/{workspace_id}/members/", {
        workspace_id: wsId,
      }),
    workspaceMemberRoleUpdate: (wsId) =>
      apiPath("/accounts/workspace/{workspace_id}/members/role/", {
        workspace_id: wsId,
      }),
    workspaceMemberRemove: (wsId) =>
      apiPath("/accounts/workspace/{workspace_id}/members/remove/", {
        workspace_id: wsId,
      }),
  },
  invite: {
    accept_invitation: (uidb64, token) =>
      apiPath("/accounts/accept-invitation/{uidb64}/{token}/", {
        uidb64,
        token,
      }),
    accept_existing_invitation: apiPath(
      "/accounts/organization/invite/accept/",
    ),
  },
  model: {
    list: apiPath("/model-hub/custom-models/"),
    details: (id) => apiPath("/model-hub/custom-models/{id}/", { id }),
    updateMetric: (id) =>
      apiPath("/model-hub/custom_models/update-metric/{id}/", { id }),
    performance: (id) => apiPath("/model-hub/performance/{id}/", { id }),
    create: apiPath("/model-hub/custom_models/create/"),
    updateDefaultDataset: (id) =>
      apiPath("/model-hub/custom_models/update-baseline/{id}/", { id }),
    modelList: apiPath("/model-hub/custom-models/list/"),
    deleteModel: () => apiPath("/model-hub/custom_models/delete/"),
    getModelDetail: (id) => apiPath("/model-hub/custom-models/{id}/", { id }),
  },
  dataset: {
    options: (id) =>
      apiPath("/model-hub/performance/options/{model_id}/", { model_id: id }),
    promptSummary: (id) =>
      apiPath("/model-hub/dataset/{dataset_id}/run-prompt-stats/", {
        dataset_id: id,
      }),
    evalsSummary: (id) =>
      apiPath("/model-hub/dataset/{dataset_id}/eval-stats/", {
        dataset_id: id,
      }),
    annotationSummary: (id) =>
      apiPath("/model-hub/dataset/{dataset_id}/annotation-summary/", {
        dataset_id: id,
      }),
    baseColumndata: apiPath("/model-hub/datasets/get-base-columns/"),
    criticalIssue: (id) =>
      apiPath("/model-hub/datasets/explanation-summary/{dataset_id}/", {
        dataset_id: id,
      }),
    criticalIssueRefresh: (id) =>
      apiPath("/model-hub/datasets/explanation-summary/{dataset_id}/refresh/", {
        dataset_id: id,
      }),
    getCompareDataset: (id) =>
      apiPath("/model-hub/datasets/{dataset_id}/compare-datasets/", {
        dataset_id: id,
      }),
    getCompareDatasetDownload: (id) =>
      apiPath("/model-hub/datasets/{dataset_id}/compare-datasets/download/", {
        dataset_id: id,
      }),
    getSummaryTable: (id) =>
      apiPath("/model-hub/datasets/{dataset_id}/compare-stats/", {
        dataset_id: id,
      }),
    getCompareDatasetRow: (compareId, rowId) =>
      apiPath("/model-hub/datasets/get-compare-row/{compare_id}/{row_id}/", {
        compare_id: compareId,
        row_id: rowId,
      }),
    deleteCompareDataset: (compareId) =>
      apiPath("/model-hub/datasets/delete-compare/{compare_id}/", {
        compare_id: compareId,
      }),
  },
  annotation: {
    list: apiPath("/model-hub/annotation-tasks/"),
    annotationLabelText: apiPath("/model-hub/annotations-labels/"),
    annotationsListByDataSetId: (dataSetId) =>
      `${apiPath("/model-hub/annotations/")}?dataset=${dataSetId}`,
    previewAnnotations: apiPath("/model-hub/annotations/preview_annotations/"),
    createNewAnnotation: apiPath("/model-hub/annotations/"),
    getAnnotationById: (id) => apiPath("/model-hub/annotations/{id}/", { id }),
    putAnnotationById: apiPath("/model-hub/annotations/"),
    annotateRow: (id) =>
      apiPath("/model-hub/annotations/{id}/annotate_row/", { id }),
    annotationsUser: (id) =>
      apiPath("/model-hub/organizations/{organization_id}/users/", {
        organization_id: id,
      }),
    deleteAnnotation: (id) => apiPath("/model-hub/annotations/{id}/", { id }),
    deleteAnnotations: apiPath("/model-hub/annotations/bulk_destroy/"),
    updateAnnotation: (annotationId) =>
      apiPath("/model-hub/annotations/{id}/update_cells/", {
        id: annotationId,
      }),
    resetAnnotation: (annotationId) =>
      apiPath("/model-hub/annotations/{id}/reset_annotations/", {
        id: annotationId,
      }),
  },
  knowledge: {
    knowledgeBase: apiPath("/model-hub/knowledge-base/"),
    list: apiPath("/model-hub/knowledge-base/get/"),
    // Pickers: every knowledge base of the organization as {id, name}.
    pickerList: apiPath("/model-hub/knowledge-base/list/"),
    dropdownList: apiPath("/model-hub/knowledge-base/list/"),
    files: apiPath("/model-hub/knowledge-base/files/"),
    readiness: apiPath("/model-hub/knowledge-base/readiness/"),
    retryFiles: apiPath("/model-hub/knowledge-base/files/retry/"),
    downloadFile: (kbId) =>
      apiPath("/model-hub/kb/{id}/download-file/", { id: kbId }),
  },
  customMetric: {
    list: (modelId) =>
      apiPath("/model-hub/custom-metric/{model_id}/", {
        model_id: modelId,
      }),
    create: apiPath("/model-hub/custom-metric/create/"),
    edit: apiPath("/model-hub/custom-metric/update/"),
    all: (modelId) =>
      apiPath("/model-hub/custom-metric/all/{model_id}/", {
        model_id: modelId,
      }),
    tagOptions: (metricId) =>
      apiPath("/model-hub/custom-metric/tag-options/{metric_id}/", {
        metric_id: metricId,
      }),
    testMetric: apiPath("/model-hub/custom-metric/test/"),
  },
  performance: {
    graphData: (id) => apiPath("/model-hub/performance/{id}/", { id }),
    tableData: (id) => apiPath("/model-hub/performance/detail/{id}/", { id }),
    tableExport: (id) => apiPath("/model-hub/performance/export/{id}/", { id }),
    getFilterOptions: (modelId) =>
      apiPath("/model-hub/performance/options/{model_id}/", {
        model_id: modelId,
      }),
    getTagDistribution: (modelId) =>
      apiPath("/model-hub/performance/tag-distribution/{model_id}/", {
        model_id: modelId,
      }),
  },
  performanceReport: {
    create: (modelId) =>
      apiPath("/model-hub/performance/report/{model_id}/", {
        model_id: modelId,
      }),
    list: (modelId) =>
      apiPath("/model-hub/performance/report/{model_id}/", {
        model_id: modelId,
      }),
    delete: (modelId, reportId) =>
      apiPath("/model-hub/performance/report/{model_id}/{report_id}/", {
        model_id: modelId,
        report_id: reportId,
      }),
  },
  connectors: {
    getDraftId: "/data-connector/draft/",
    getDraftData: "/data-connector/draft/",
    testConnection: "/data-connector/test/",
    updateDraft: "/data-connector/draft/",
  },
  connections: {
    getConnectionCount: "/data-connector/connection-count/",
    createConnection: "/data-connector/connection/",
    getConnectionList: "/data-connector/connection/",
    getConnectionJobs: "/data-connector/jobs/",
    deleteConnection: "/data-connector/connection/",
    updateConnection: "/data-connector/connection/",
  },
  optimization: {
    createOptimization: apiPath("/model-hub/optimize-dataset/"),
    stopOptimization: (id) =>
      apiPath("/model-hub/dataset-optimization/{id}/stop/", { id: id }),
    getAll: apiPath("/model-hub/optimize-dataset/"),
    getColumns: (id) =>
      apiPath("/model-hub/optimize-dataset/{model_id}/column-config/", {
        model_id: id,
      }),
    updateColumns: (id) =>
      apiPath("/model-hub/optimize-dataset/{model_id}/column-config/", {
        model_id: id,
      }),
    getOptimizeRightAnswer: (model_id, optimization_id) =>
      apiPath(
        "/model-hub/optimize-dataset/{model_id}/right-answers/{optimization_id}/",
        { model_id: model_id, optimization_id: optimization_id },
      ),
    getRightAnsColumns: (model_id, optimization_id) =>
      apiPath(
        "/model-hub/optimize-dataset/{model_id}/column-config/right-answers/{optimization_id}/",
        { model_id: model_id, optimization_id: optimization_id },
      ),
    updateRightAnsColumns: (model_id, optimization_id) =>
      apiPath(
        "/model-hub/optimize-dataset/{model_id}/column-config/right-answers/{optimization_id}/",
        { model_id: model_id, optimization_id: optimization_id },
      ),
    getPromptTemplateExplore: (model_id, optimization_id) =>
      apiPath(
        "/model-hub/optimize-dataset/{model_id}/prompt-template-explore/{optimization_id}/",
        { model_id: model_id, optimization_id: optimization_id },
      ),
    getPromptTemplateExploreColumns: (model_id, optimization_id) =>
      apiPath(
        "/model-hub/optimize-dataset/{model_id}/column-config/prompt-template-explore/{optimization_id}/",
        { model_id: model_id, optimization_id: optimization_id },
      ),
    updatePromptTemplateExploreColumns: (model_id, optimization_id) =>
      apiPath(
        "/model-hub/optimize-dataset/{model_id}/column-config/prompt-template-explore/{optimization_id}/",
        { model_id: model_id, optimization_id: optimization_id },
      ),
    getPromptTemplateResults: (modelId, optimizationId) =>
      apiPath(
        "/model-hub/optimize-dataset/{model_id}/prompt-template-result/{optimization_id}/",
        { model_id: modelId, optimization_id: optimizationId },
      ),
    getOptimizationDetail: (modelId, optimizationId) =>
      apiPath("/model-hub/optimize-dataset/{model_id}/{optimization_id}/", {
        model_id: modelId,
        optimization_id: optimizationId,
      }),
  },
  settings: {
    teams: {
      getMemberList: apiPath("/accounts/team/users/"),
      deleteMember: (id) =>
        apiPath("/accounts/team/users/{member_id}/", { member_id: id }),
      inviteMember: apiPath("/accounts/team/users/"),
    },
    apiKeys: apiPath("/model-hub/api-keys/"),
    customModal: {
      getCustomModal: apiPath("/model-hub/custom-models/"),
      createCustomModal: apiPath("/model-hub/custom_models/create/"),
      editCustomModel: apiPath("/model-hub/custom_models/edit/"),
      customModelPrices: (id) =>
        apiPath("/model-hub/custom_models/{id}/prices/", { id }),
      deleteModel: apiPath("/model-hub/custom_models/delete/"),
    },
    getLatestPrices: apiPath("/usage/get_latest_prices/"),
    usageTotals: apiPath("/usage/workspace-usage-summary/"),
    workspaceUsage: apiPath("/usage/workspace-eval-summary/"),
    usageMetrics: apiPath("/usage/usage-summary/"),
    v2: {
      usageOverview: apiPath("/usage/v2/usage-overview/"),
      usageTimeSeries: apiPath("/usage/v2/usage-time-series/"),
      usageWorkspaceBreakdown: apiPath("/usage/v2/usage-workspace-breakdown/"),
      plansAndAddons: apiPath("/usage/v2/plans-and-addons/"),
      billingOverview: apiPath("/usage/v2/billing-overview/"),
      invoices: apiPath("/usage/v2/invoices/"),
      invoiceDetail: (id) =>
        apiPath("/usage/v2/invoices/{invoice_id}/", { invoice_id: id }),
      invoiceBreakdown: (id) =>
        apiPath("/usage/v2/invoices/{invoice_id}/breakdown/", {
          invoice_id: id,
        }),
      notifications: apiPath("/usage/v2/notifications/"),
      budgets: apiPath("/usage/v2/budgets/"),
      budgetDetail: (id) =>
        apiPath("/usage/v2/budgets/{budget_id}/", { budget_id: id }),
      upgradeToPayg: apiPath("/usage/v2/upgrade-to-payg/"),
      downgradeToFree: apiPath("/usage/v2/downgrade-to-free/"),
      addAddon: apiPath("/usage/v2/add-addon/"),
      removeAddon: apiPath("/usage/v2/remove-addon/"),
      reinstateAddon: apiPath("/usage/v2/reinstate-addon/"),
      packs: apiPath("/usage/v2/packs/"),
      packAttach: (slug) => apiPath("/usage/v2/packs/{slug}/attach/", { slug }),
      packDetach: (slug) => apiPath("/usage/v2/packs/{slug}/detach/", { slug }),
      paymentMethods: apiPath("/usage/v2/payment-methods/"),
      paymentMethodSetupIntent: apiPath(
        "/usage/v2/payment-methods/setup-intent/",
      ),
      paymentMethodDefault: (pmId) =>
        apiPath("/usage/v2/payment-methods/{pm_id}/default/", { pm_id: pmId }),
      paymentMethodDelete: (pmId) =>
        apiPath("/usage/v2/payment-methods/{pm_id}/", { pm_id: pmId }),
      deploymentInfo: apiPath("/api/deployment-info/"),
    },
  },
  ossSetup: {
    setupChecks: apiPath("/api/setup-checks/"),
  },
  tools: {
    create: apiPath("/model-hub/tools/"),
    update: (id) => apiPath("/model-hub/tools/{id}/", { id: id }),
  },
  secrets: {
    list: apiPath("/model-hub/secrets/"),
    create: apiPath("/model-hub/secrets/"),
  },
  huggingFace: {
    list: apiPath("/model-hub/datasets/huggingface/list/"),
    detail: apiPath("/model-hub/datasets/huggingface/detail/"),
    addHuggingFaceRow: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/add_rows_from_huggingface/", {
        dataset_id: datasetId,
      }),
  },
  develop: {
    modelList: apiPath("/model-hub/api/models_list/"),
    modelParams: apiPath("/model-hub/api/model_parameters/"),
    getDatasets: () => apiPath("/model-hub/develops/get-datasets/"),
    getDerivedDatasets: (datasetId) =>
      apiPath("/model-hub/develops/get-derived-datasets/{dataset_id}/", {
        dataset_id: datasetId,
      }),
    getDatasetList: () => apiPath("/model-hub/develops/get-datasets-names/"),
    // Dataset access, the workspace's public-link policy and the audit log
    // (api/develop/dataset-access.js).
    datasetAccess: (datasetId) =>
      apiPath("/model-hub/datasets/{dataset_id}/access/", {
        dataset_id: datasetId,
      }),
    workspaceSharingPolicy: (workspaceId) =>
      apiPath("/model-hub/workspaces/{workspace_id}/sharing-policy/", {
        workspace_id: workspaceId,
      }),
    auditLog: apiPath("/model-hub/audit/"),
    decisionModels: apiPath("/agentcc/decisions/models/"),
    getCellData: apiPath("/model-hub/develops/get-cell-data/"),
    getRowsDiff: apiPath("/model-hub/experiments/v2/row-diff/"),
    getDatasetColumns: (datasetId) =>
      apiPath("/model-hub/dataset/columns/{dataset_id}/", {
        dataset_id: datasetId,
      }),
    getJsonColumnSchema: (datasetId) =>
      apiPath("/model-hub/dataset/{dataset_id}/json-schema/", {
        dataset_id: datasetId,
      }),
    getDatasetDetail: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/get-dataset-table/", {
        dataset_id: datasetId,
      }),
    updateCellValue: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/update_cell_value/", {
        dataset_id: datasetId,
      }),
    downloadDataset: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/download_dataset/", {
        dataset_id: datasetId,
      }),
    updateDataset: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/edit_dataset_behavior/", {
        dataset_id: datasetId,
      }),
    uploadDatasetLocalFile: apiPath(
      "/model-hub/develops/create-dataset-from-local-file/",
    ),
    uploadDatasetRow: apiPath("/model-hub/develops/add_rows_from_file/"),
    addEmptyRow: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/add_empty_rows/", {
        dataset_id: datasetId,
      }),
    getSyntheticConfig: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/synthetic-config/", {
        dataset_id: datasetId,
      }),
    createSyntheticDataset: apiPath(
      "/model-hub/develops/create-synthetic-dataset/",
    ),
    updateSyntheticDataset: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/update-synthetic-config/", {
        dataset_id: datasetId,
      }),
    addSyntheticDataset: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/add_synthetic_data/", {
        dataset_id: datasetId,
      }),
    createDatasetManually: apiPath(
      "/model-hub/develops/create-dataset-manually/",
    ),
    createEmptyDataset: apiPath("/model-hub/develops/create-empty-dataset/"),
    getHuggingFaceDataset: apiPath(
      "/model-hub/develops/get-huggingface-dataset-config/",
    ),
    createHuggingFaceDataset: apiPath(
      "/model-hub/develops/create-dataset-from-huggingface/",
    ),
    cloneDataset: (newDatasetId) =>
      apiPath("/model-hub/develops/clone-dataset/{dataset_id}/", {
        dataset_id: newDatasetId,
      }),
    createFromExistingDataset: apiPath("/model-hub/develops/add-as-new/"),
    addAsNewDataset: (datasetId) =>
      apiPath("/model-hub/develops/{exp_dataset_id}/create-dataset/", {
        exp_dataset_id: datasetId,
      }),
    individualExperimentDataset: (datasetId) =>
      apiPath(
        "/model-hub/develops/{experiment_dataset_id}/get-experiment-dataset-table/",
        { experiment_dataset_id: datasetId },
      ),
    addColumn: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/add_static_column/", {
        dataset_id: datasetId,
      }),
    addMultipleColumns: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/add_multiple_static_columns/", {
        dataset_id: datasetId,
      }),
    updateColumnName: (datasetId, columnId) =>
      apiPath(
        "/model-hub/develops/{dataset_id}/update_column_name/{column_id}/",
        { dataset_id: datasetId, column_id: columnId },
      ),
    updateColumnType: (datasetId, columnId) =>
      apiPath(
        "/model-hub/develops/{dataset_id}/update_column_type/{column_id}/",
        { dataset_id: datasetId, column_id: columnId },
      ),
    deleteColumn: (datasetId, columnId) =>
      apiPath("/model-hub/develops/{dataset_id}/delete_column/{column_id}/", {
        dataset_id: datasetId,
        column_id: columnId,
      }),
    deleteDataset: () => apiPath("/model-hub/develops/delete_dataset/"),
    addDatasetColumn: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/add_columns/", {
        dataset_id: datasetId,
      }),
    addRowFromExistingDataset: (datasetId) =>
      apiPath(
        "/model-hub/develops/{dataset_id}/add_rows_from_existing_dataset/",
        { dataset_id: datasetId },
      ),
    getRowData: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/get-row-data/", {
        dataset_id: datasetId,
      }),
    addColumns: {
      apiCall: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/add-api-column/", {
          dataset_id: datasetId,
        }),
      extractEntities: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/extract-entities/", {
          dataset_id: datasetId,
        }),
      classifyColumn: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/classify-column/", {
          dataset_id: datasetId,
        }),
      extractJsonKey: (datasetId) =>
        apiPath("/model-hub/develops/{dataset_id}/extract-json-column/", {
          dataset_id: datasetId,
        }),
      addVectorDBColumn: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/add_vector_db_column/", {
          dataset_id: datasetId,
        }),
      preview: (datasetId, operationType) =>
        apiPath("/model-hub/datasets/{dataset_id}/preview/{operation_type}/", {
          dataset_id: datasetId,
          operation_type: operationType,
        }),
      conditionalnode: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/conditional-column/", {
          dataset_id: datasetId,
        }),
      getColumnConfig: (columnId) =>
        apiPath("/model-hub/columns/{column_id}/operation-config/", {
          column_id: columnId,
        }),
      updateDynamicColumn: (columnId) =>
        apiPath("/model-hub/columns/{column_id}/rerun-operation/", {
          column_id: columnId,
        }),
    },
    deleteDatasetRow: (datasetId) =>
      apiPath("/model-hub/develops/{dataset_id}/delete_row/", {
        dataset_id: datasetId,
      }),
    duplicateDatasetRows: (datasetId) =>
      apiPath("/model-hub/datasets/{dataset_id}/duplicate-rows/", {
        dataset_id: datasetId,
      }),
    createDatasetRows: (datasetId) =>
      apiPath("/model-hub/datasets/{dataset_id}/duplicate/", {
        dataset_id: datasetId,
      }),
    mergeDatasetRows: (datasetId) =>
      apiPath("/model-hub/datasets/{dataset_id}/merge/", {
        dataset_id: datasetId,
      }),
    evaluateRows: () => apiPath("/model-hub/evaluate-rows/"),
    evaluateRunRows: () => apiPath("/model-hub/run-prompt-for-rows/"),
    eval: {
      createCustomEval: apiPath("/model-hub/create_custom_evals/"),
      getEvalsList: (datasetId) =>
        apiPath("/model-hub/develops/{dataset_id}/get_evals_list/", {
          dataset_id: datasetId,
        }),
      getCompareEvalsList: () =>
        apiPath("/model-hub/datasets/compare/get-evals-list/"),
      getPreviouslyConfiguredEvalTemplateConfig: (datasetId, templateId) =>
        apiPath(
          "/model-hub/develops/{dataset_id}/get_eval_structure/{eval_id}/",
          { dataset_id: datasetId, eval_id: templateId },
        ),
      addEval: (datasetId) =>
        apiPath("/model-hub/develops/{dataset_id}/add_user_eval/", {
          dataset_id: datasetId,
        }),
      addCompareEval: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/compare-datasets/add-eval/", {
          dataset_id: datasetId,
        }),
      runEvals: (datasetId) =>
        apiPath("/model-hub/develops/{dataset_id}/start_evals_process/", {
          dataset_id: datasetId,
        }),
      compareRunEvals: (datasetId) =>
        apiPath(
          "/model-hub/datasets/{dataset_id}/compare-datasets/start-eval/",
          { dataset_id: datasetId },
        ),
      deleteEval: (datasetId, evalId) =>
        apiPath(
          "/model-hub/develops/{dataset_id}/delete_user_eval/{eval_id}/",
          { dataset_id: datasetId, eval_id: evalId },
        ),
      bulkDeleteEvals: (datasetId) =>
        apiPath("/model-hub/develops/{dataset_id}/bulk_delete_user_evals/", {
          dataset_id: datasetId,
        }),
      editEval: (datasetId, evalId) =>
        apiPath(
          "/model-hub/develops/{dataset_id}/edit_and_run_user_eval/{eval_id}/",
          { dataset_id: datasetId, eval_id: evalId },
        ),
      stopEval: (datasetId, evalId) =>
        apiPath("/model-hub/develops/{dataset_id}/stop_user_eval/{eval_id}/", {
          dataset_id: datasetId,
          eval_id: evalId,
        }),
      testEval: (datasetId) =>
        apiPath("/model-hub/develops/{dataset_id}/preview_run_eval/", {
          dataset_id: datasetId,
        }),
      getFunctionEvalsList: apiPath("/model-hub/develops/get_function_list/"),
      addFeedback: apiPath("/model-hub/feedback/"),
      getFeedbackTemplate: apiPath("/model-hub/feedback/get_template/"),
      getFeedbackTemplateTrace: (id) =>
        apiPath("/tracer/custom-eval-config/{id}/", { id }),
      updateFeedback: apiPath("/model-hub/feedback/submit-feedback/"),
      getFeedbackDetails: apiPath("/model-hub/feedback/get-feedback-details/"),
      getEvalLogs: apiPath("/model-hub/get-eval-logs"),
      runCellErrorLocalizer: (cellId) =>
        apiPath("/model-hub/cells/{cell_id}/run-error-localizer/", {
          cell_id: cellId,
        }),
      getCellErrorLocalizer: (cellId) =>
        apiPath("/model-hub/cells/{cell_id}/run-error-localizer/", {
          cell_id: cellId,
        }),
      getEvalsLogs: apiPath("/model-hub/get-eval-logs-details"),
      getEvalMetrics: apiPath("/model-hub/get-eval-metrics"),
      getEvalTemplates: apiPath("/model-hub/get-eval-templates"),
      listEvalTemplates: apiPath("/model-hub/eval-templates/list/"),
      listEvalTemplateCharts: apiPath("/model-hub/eval-templates/list-charts/"),
      bulkDeleteEvalTemplates: apiPath(
        "/model-hub/eval-templates/bulk-delete/",
      ),
      createEvalTemplateV2: apiPath("/model-hub/eval-templates/create-v2/"),
      createCompositeEval: apiPath(
        "/model-hub/eval-templates/create-composite/",
      ),
      getEvalVersions: (id) =>
        apiPath("/model-hub/eval-templates/{template_id}/versions/", {
          template_id: id,
        }),
      createEvalVersion: (id) =>
        apiPath("/model-hub/eval-templates/{template_id}/versions/create/", {
          template_id: id,
        }),
      setDefaultVersion: (templateId, versionId) =>
        apiPath(
          "/model-hub/eval-templates/{template_id}/versions/{version_id}/set-default/",
          { template_id: templateId, version_id: versionId },
        ),
      restoreVersion: (templateId, versionId) =>
        apiPath(
          "/model-hub/eval-templates/{template_id}/versions/{version_id}/restore/",
          { template_id: templateId, version_id: versionId },
        ),
      getCompositeDetail: (id) =>
        apiPath("/model-hub/eval-templates/{template_id}/composite/", {
          template_id: id,
        }),
      executeCompositeEval: (id) =>
        apiPath("/model-hub/eval-templates/{template_id}/composite/execute/", {
          template_id: id,
        }),
      executeCompositeEvalAdhoc: apiPath(
        "/model-hub/eval-templates/composite/execute-adhoc/",
      ),
      getEvalDetail: (id) =>
        apiPath("/model-hub/eval-templates/{template_id}/detail/", {
          template_id: id,
        }),
      updateEvalTemplate: (id) =>
        apiPath("/model-hub/eval-templates/{template_id}/update/", {
          template_id: id,
        }),
      getEvalUsage: (id) =>
        apiPath("/model-hub/eval-templates/{template_id}/usage/", {
          template_id: id,
        }),
      getEvalFeedbackList: (id) =>
        apiPath("/model-hub/eval-templates/{template_id}/feedback-list/", {
          template_id: id,
        }),
      // Ground Truth (Phase 9)
      getGroundTruthList: (id) =>
        apiPath("/model-hub/eval-templates/{template_id}/ground-truth/", {
          template_id: id,
        }),
      uploadGroundTruth: (id) =>
        apiPath(
          "/model-hub/eval-templates/{template_id}/ground-truth/upload/",
          { template_id: id },
        ),
      groundTruthSetup: (id) =>
        apiPath("/model-hub/ground-truth/{ground_truth_id}/setup/", {
          ground_truth_id: id,
        }),
      groundTruthData: (id) =>
        apiPath("/model-hub/ground-truth/{ground_truth_id}/data/", {
          ground_truth_id: id,
        }),
      groundTruthStatus: (id) =>
        apiPath("/model-hub/ground-truth/{ground_truth_id}/status/", {
          ground_truth_id: id,
        }),
      groundTruthEmbed: (id) =>
        apiPath("/model-hub/ground-truth/{ground_truth_id}/embed/", {
          ground_truth_id: id,
        }),
      deleteGroundTruth: (id) =>
        apiPath("/model-hub/ground-truth/{ground_truth_id}/", {
          ground_truth_id: id,
        }),
      runEval: apiPath("/model-hub/test-evaluation/"),
      getEvalConfigs: apiPath("/model-hub/get-eval-config"),
      getEvalNames: apiPath("/model-hub/get-eval-template-names"),
      aiFilter: apiPath("/model-hub/ai-filter/"),
      aiEvalWriter: apiPath("/model-hub/ai-eval-writer/"),
      summaryTemplates: apiPath("/model-hub/eval-summary-templates/"),
      summaryTemplate: (id) =>
        apiPath("/model-hub/eval-summary-templates/{template_id}/", {
          template_id: id,
        }),
      evalPlayground: apiPath("/model-hub/eval-playground/"),
      updateEvalsTemplate: apiPath("/model-hub/update-eval-template/"),
      testEvaluation: apiPath("/model-hub/test-evaluation/"),
      addEvalsFeedback: apiPath("/model-hub/eval-playground/feedback/"),
      duplicateEvalsTemplate: apiPath("/model-hub/duplicate-eval-template/"),
      deleteEvalsTemplate: apiPath("/model-hub/delete-eval-template/"),
      evalsSDKCode: apiPath("/model-hub/eval-sdk-code/"),
      groupEvals: apiPath("/model-hub/eval-groups/"),
      editGroupEvalList: apiPath("/model-hub/eval-groups/edit-eval-list/"),
      applyEvalGroup: apiPath("/model-hub/eval-groups/apply-eval-group/"),
    },
    runPrompt: {
      create: apiPath("/model-hub/develops/add_run_prompt_column/"),
      preview: apiPath("/model-hub/develops/preview_run_prompt_column/"),
      runPromptOptions: apiPath(
        "/model-hub/develops/retrieve_run_prompt_options/",
      ),
      voiceOptions: apiPath("/model-hub/api/model_voices/"),
      createCustomVoice: apiPath("/model-hub/tts-voices/"),
      createTemplateId: apiPath("/model-hub/prompt-templates/"),
      createPromptDraft: apiPath("/model-hub/prompt-templates/create-draft/"),
      getPrompt: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/", { id: id }),
      getNameChange: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/save-name/", { id: id }),
      generatePrompt: apiPath("/model-hub/prompt-templates/generate-prompt/"),
      generateVariables: apiPath(
        "/model-hub/prompt-templates/generate-variables/",
      ),
      getStatus: (/** @type {string} */ id) =>
        apiPath("/model-hub/prompt-templates/{id}/get-run-status/", { id: id }),
      getPromptVersions: () => apiPath("/model-hub/prompt-history-executions/"),
      // https://dev.api.futureagi.com/model-hub/prompt-templates/6b6b4d0b-ef4f-4a8b-82e9-2d2bbaedc6b5/run_template/
      runTemplatePrompt: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/run_template/", { id: id }),
      getRunPrompt: () =>
        apiPath("/model-hub/develops/retrieve_run_prompt_column_config/"),
      editRunPrompt: () =>
        apiPath("/model-hub/develops/edit_run_prompt_column/"),
      applyVariables: () => apiPath("/model-hub/get-column-values/"),
      promptExecutions: () => apiPath("/model-hub/prompt-executions/"),
      promptDelete: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/", { id: id }),
      promptMultiDelete: apiPath("/model-hub/prompt-templates/bulk-delete/"),
      analyzePrompt: apiPath("/model-hub/prompt-templates/analyze-prompt/"),
      improvePrompt: apiPath("/model-hub/prompt-templates/improve-prompt/"),
      updatePrompt: apiPath("/model-hub/prompt-templates/improve-prompt/"),
      responseSchema: apiPath("/model-hub/response_schema/"),
      saveDefaultPrompt: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/set_default/", { id: id }),
      commitSavePrompt: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/commit/", { id: id }),
      getAllVariables: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/all-variables/", { id: id }),
      getDerivedVariables: (id) =>
        apiPath("/model-hub/prompt-templates/{prompt_id}/derived-variables/", {
          prompt_id: id,
        }),
      getDerivedVariableSchema: (id, columnName) =>
        apiPath(
          "/model-hub/prompt-templates/{prompt_id}/derived-variables/{column_name}/schema/",
          { prompt_id: id, column_name: columnName },
        ),
      extractDerivedVariables: (id) =>
        apiPath(
          "/model-hub/prompt-templates/{prompt_id}/derived-variables/extract/",
          { prompt_id: id },
        ),
      previewDerivedVariables: apiPath(
        "/model-hub/prompt-templates/derived-variables/preview/",
      ),
      getDatasetDerivedVariables: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/derived-variables/", {
          dataset_id: datasetId,
        }),
      compareVersions: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/compare-versions/", {
          id: id,
        }),
      addDraftInPrompt: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/add-new-draft/", { id: id }),
      stopGenerating: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/stop-streaming/", { id: id }),
      getEvaluationData: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/evaluations/", { id: id }),
      getEvaluationConfigs: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/evaluation-configs/", {
          id: id,
        }),
      createOrUpdateEvalConfig: (id) =>
        apiPath("/model-hub/prompt-templates/{id}/update-evaluation-configs/", {
          id: id,
        }),
      deleteEvalConfig: (promptTemplate, evalId) =>
        withQuery(
          apiPath(
            "/model-hub/prompt-templates/{id}/delete-evaluation-config/",
            { id: promptTemplate },
          ),
          { id: evalId },
        ),
      bulkDeleteEvalConfigs: (promptTemplate) =>
        apiPath(
          "/model-hub/prompt-templates/{id}/bulk-delete-evaluation-configs/",
          { id: promptTemplate },
        ),
      runEvalsOnMultipleVersions: (id) =>
        apiPath(
          "/model-hub/prompt-templates/{id}/run-evals-on-multiple-versions/",
          { id: id },
        ),
      promptLabels: apiPath("/model-hub/prompt-labels/"),
      createPromptLabel: apiPath("/model-hub/prompt-labels/"),
      deletePromptLabel: (id) =>
        apiPath("/model-hub/prompt-labels/{id}/", { id: id }),
      assignLabels: (promptId, labelId) =>
        apiPath(
          "/model-hub/prompt-labels/{template_id}/{label_id}/assign-label-by-id/",
          { template_id: promptId, label_id: labelId },
        ),
      assignMultipleLabels: apiPath(
        "/model-hub/prompt-labels/assign-multiple-labels/",
      ),
      removeLabel: () => apiPath("/model-hub/prompt-labels/remove/"),
      getPromptMetrics: () => apiPath("/model-hub/prompt/metrics/"),
      getPromptSpanMetrics: () => apiPath("/model-hub/prompt/span-metrics/"),
      promptMetricEmptyScreen: () =>
        apiPath("/model-hub/prompt/metrics/empty-screen"),
      promptFolder: apiPath("/model-hub/prompt-folders/"),
      promptFolderId: (id) =>
        apiPath("/model-hub/prompt-folders/{id}/", { id: id }),
      movePrompt: (folderId) =>
        apiPath("/model-hub/prompt-templates/{id}/save-prompt-folder/", {
          id: folderId,
        }),
      promptTemplate: apiPath("/model-hub/prompt-base-templates/"),
      promptTemplateId: (id) =>
        apiPath("/model-hub/prompt-base-templates/{id}/", { id: id }),
      categories: apiPath(
        "/model-hub/prompt-base-templates/get-all-categories/",
      ),
    },
    optimizeDevelop: {
      columnInfo: apiPath("/model-hub/metrics/by-column/"),
      create: apiPath("/model-hub/optimisation/create/"),
      list: apiPath("/model-hub/optimisation/"),
      detail: (optimizationId) =>
        apiPath("/model-hub/optimisation/{id}/details/", {
          id: optimizationId,
        }),
    },
    datasetOptimization: {
      create: apiPath("/model-hub/dataset-optimization/"),
      list: apiPath("/model-hub/dataset-optimization/"),
      detail: (id) =>
        apiPath("/model-hub/dataset-optimization/{id}/", { id: id }),
      steps: (id) =>
        apiPath("/model-hub/dataset-optimization/{id}/steps/", { id: id }),
      graph: (id) =>
        apiPath("/model-hub/dataset-optimization/{id}/graph/", { id: id }),
      trialPrompt: (id, trialId) =>
        apiPath(
          "/model-hub/dataset-optimization/{id}/trial/{trial_id}/prompt/",
          { id: id, trial_id: trialId },
        ),
      trialDetail: (id, trialId) =>
        apiPath("/model-hub/dataset-optimization/{id}/trial/{trial_id}/", {
          id: id,
          trial_id: trialId,
        }),
      trialScenarios: (id, trialId) =>
        apiPath(
          "/model-hub/dataset-optimization/{id}/trial/{trial_id}/scenarios/",
          { id: id, trial_id: trialId },
        ),
      trialEvaluations: (id, trialId) =>
        apiPath(
          "/model-hub/dataset-optimization/{id}/trial/{trial_id}/evaluations/",
          { id: id, trial_id: trialId },
        ),
    },
    experiment: {
      index: apiPath("/model-hub/experiments/v2/"),
      update: (id) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/", {
          experiment_id: id,
        }),
      create: () => apiPath("/model-hub/experiments/v2/"),
      getExperimentDetails: (id) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/", {
          experiment_id: id,
        }),
      ciSummary: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/ci-summary/", {
          experiment_id: experimentId,
        }),
      // GET · PUT · DELETE an experiment's run schedule
      schedule: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/schedule/", {
          experiment_id: experimentId,
        }),
      experimentListPaginated: apiPath("/model-hub/experiments/v2/list/"),
      experimentList: apiPath("/model-hub/experiment-detail/"),
      experimentDetail: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/rows/", {
          experiment_id: experimentId,
        }),
      downloadExperiment: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/download/", {
          experiment_id: experimentId,
        }),
      runEvaluation: (experimentId) =>
        apiPath("/model-hub/experiments/{experiment_id}/run-evaluations/", {
          experiment_id: experimentId,
        }),
      addEval: (experimentId) =>
        apiPath("/model-hub/experiments/{experiment_id}/add-eval/", {
          experiment_id: experimentId,
        }),
      summaryEvaluators: (experimentId) =>
        apiPath(
          "/model-hub/experiments/v2/{experiment_id}/summary-evaluators/",
          {
            experiment_id: experimentId,
          },
        ),
      summaryScores: (experimentId, runId) =>
        apiPath(
          "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/summary-scores/",
          { experiment_id: experimentId, run_id: runId },
        ),
      getSummary: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/stats/", {
          experiment_id: experimentId,
        }),
      compareExperiments: (experimentId) =>
        apiPath(
          "/model-hub/experiments/v2/{experiment_id}/compare-experiments/",
          { experiment_id: experimentId },
        ),
      comparison: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/comparisons/", {
          experiment_id: experimentId,
        }),
      // deleteExperiment: () => `/model-hub/experiments/delete/`,
      rerun: apiPath("/model-hub/experiments/v2/re-run/"),
      delete: apiPath("/model-hub/experiments/v2/delete/"),
      stop: (id) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/stop/", {
          experiment_id: id,
        }),
      rowDetail: (experimentId, rowId) =>
        apiPath("/model-hub/experiments/{experiment_id}/{row_id}/", {
          experiment_id: experimentId,
          row_id: rowId,
        }),
      reRunExperimentCell: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/rerun-cells/", {
          experiment_id: experimentId,
        }),
      suggestName: (datasetId) =>
        apiPath("/model-hub/experiments/v2/suggest-name/{dataset_id}/", {
          dataset_id: datasetId,
        }),
      validateName: apiPath("/model-hub/experiments/v2/validate-name/"),
      carryOverPreview: () =>
        apiPath("/model-hub/experiments/v2/carry-over-preview/"),
      getExperimentJSONSchema: (expId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/json-schema/", {
          experiment_id: expId,
        }),
      getExperimentDerivedVariables: (expId) =>
        apiPath(
          "/model-hub/experiments/v2/{experiment_id}/derived-variables/",
          { experiment_id: expId },
        ),
      feedback: {
        getTemplate: (experimentId) =>
          apiPath(
            "/model-hub/experiments/v2/{experiment_id}/feedback/get-template/",
            { experiment_id: experimentId },
          ),
        create: (experimentId) =>
          apiPath("/model-hub/experiments/v2/{experiment_id}/feedback/", {
            experiment_id: experimentId,
          }),
        getDetails: (experimentId) =>
          apiPath(
            "/model-hub/experiments/v2/{experiment_id}/feedback/get-feedback-details/",
            { experiment_id: experimentId },
          ),
        submit: (experimentId) =>
          apiPath(
            "/model-hub/experiments/v2/{experiment_id}/feedback/submit-feedback/",
            { experiment_id: experimentId },
          ),
      },
    },
    datasetRows: {
      // GET N7 runs across experiments for one row
      runs: (datasetId, rowId) =>
        apiPath("/model-hub/datasets/{dataset_id}/rows/{row_id}/runs/", {
          dataset_id: datasetId,
          row_id: rowId,
        }),
      // POST R6 add experiment results to a dataset (the target dataset's
      // id, or `new`: datasets/new/rows/from-results/ is its own route)
      fromResults: (targetDatasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/rows/from-results/", {
          dataset_id: targetDatasetId,
        }),
      // GET one row's activity (edits, runs, comments)
      activity: (datasetId, rowId) =>
        apiPath("/model-hub/datasets/{dataset_id}/rows/{row_id}/activity/", {
          dataset_id: datasetId,
          row_id: rowId,
        }),
    },
    datasetRuns: {
      // GET one run by its id: status, item counts, summary (Try on one row,
      // the `?run=` page)
      run: (runId) =>
        apiPath("/model-hub/experiment-runs/{run_id}/", { run_id: runId }),
      // GET R1 runs on a dataset (leaderboard, pickers)
      list: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/runs/", {
          dataset_id: datasetId,
        }),
      // GET each evaluator's score over the finished runs, oldest first
      trend: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/experiment-trend/", {
          dataset_id: datasetId,
        }),
      // PUT · DELETE R2 pinned dataset baseline
      baseline: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/baseline/", {
          dataset_id: datasetId,
        }),
      // GET R3 results grid (+ summary on page 0)
      results: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/results/", {
          dataset_id: datasetId,
        }),
      // GET R5 analysis (Summary tab)
      analysis: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/results/analysis/", {
          dataset_id: datasetId,
        }),
      // POST E2 resume selected runs of an experiment
      resume: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/resume/", {
          experiment_id: experimentId,
        }),
      // POST V2 submit pairwise or rubric result review votes
      resultReviews: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/result-reviews/", {
          dataset_id: datasetId,
        }),
    },
    w5: {
      // POST test (dry_run), create or edit an expression column
      addExpressionColumn: (datasetId) =>
        apiPath("/model-hub/develops/{dataset_id}/add_expression_column/", {
          dataset_id: datasetId,
        }),
      // GET · PUT a dataset's custom result columns
      resultColumns: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/result-columns/", {
          dataset_id: datasetId,
        }),
      // GET the custom columns' values over a results view
      resultColumnValues: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/result-columns/values/", {
          dataset_id: datasetId,
        }),
      // GET · PUT a dataset's run metrics (formulas); GET ?runs= values
      derivedMetrics: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/derived-metrics/", {
          dataset_id: datasetId,
        }),
      // GET · PUT a dataset's classification setup; GET ?runs= metrics
      classification: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/classification/", {
          dataset_id: datasetId,
        }),
      // GET options / one result · POST run best of N
      bestOf: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/best-of/", {
          dataset_id: datasetId,
        }),
      // Analysis workbench paths, read through
      // sections/common/Analysis/workbench/w5Api.js.
      // GET two runs' rows matched by a key
      resultsMatch: apiPath("/model-hub/results/match/"),
      // POST promote a dataset preview evaluation into a persisted ranked ExperimentRun
      promotePreviewRun: (datasetId) =>
        apiPath(
          "/model-hub/datasets/{dataset_id}/experiment-runs/promote-preview/",
          {
            dataset_id: datasetId,
          },
        ),
      // GET · POST leaderboards across datasets
      leaderboards: apiPath("/model-hub/leaderboards/"),
      // GET · PATCH · DELETE one leaderboard
      leaderboard: (leaderboardId) =>
        apiPath("/model-hub/leaderboards/{leaderboard_id}/", {
          leaderboard_id: leaderboardId,
        }),
      // GET · POST workspace tags (sections/common/Tags/useTags.js)
      tags: apiPath("/model-hub/tags/"),
      // PATCH · DELETE one tag
      tag: (tagId) => apiPath("/model-hub/tags/{tag_id}/", { tag_id: tagId }),
      // PUT the tags on one experiment
      experimentTags: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/tags/", {
          experiment_id: experimentId,
        }),
    },
    // Side by side task compare and its review state: hooks in
    // api/develop/r3.js.
    r3: {
      // GET side-by-side task compare (?row=&runs=&trials=)
      taskCompare: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/task-compare/", {
          dataset_id: datasetId,
        }),
      // GET · POST per-user review state of one task (?row=&runs=)
      taskReview: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/task-compare/review/", {
          dataset_id: datasetId,
        }),
      // GET · POST saved views (grid, leaderboard, row layouts)
      savedViews: apiPath("/model-hub/r3/saved-views/"),
      // PUT · DELETE one saved view
      savedView: (viewId) =>
        apiPath("/model-hub/r3/saved-views/{view_id}/", {
          view_id: viewId,
        }),
    },
    apiKey: {
      create: apiPath("/model-hub/api-keys/"),
      status: apiPath("/model-hub/develops/provider-status/"),
      update: apiPath("/model-hub/api-keys/"),
      delete: (id) => apiPath("/model-hub/api-keys/{id}/", { id: id }),
    },
    w9: {
      datasetsQuery: apiPath("/model-hub/datasets/query/"),
      datasetFolders: apiPath("/model-hub/dataset-folders/"),
      datasetFolder: (folderId) =>
        apiPath("/model-hub/dataset-folders/{folder_id}/", {
          folder_id: folderId,
        }),
      datasetFoldersMove: apiPath("/model-hub/dataset-folders/move-datasets/"),
      datasetStar: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/star/", {
          dataset_id: datasetId,
        }),
    },
    // Dataset splits (api/develop/dataset-splits.js, row-view.js). Callers
    // append "membership/" to list, so it ends in a slash.
    splits: {
      list: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/splits/", {
          dataset_id: datasetId,
        }),
      detail: (datasetId, splitId) =>
        apiPath("/model-hub/datasets/{dataset_id}/splits/{split_id}/", {
          dataset_id: datasetId,
          split_id: splitId,
        }),
    },
    // Dataset imports and saved import sources (api/develop/r2.js,
    // sections/common/AddData/importSourcesApi.js). Served routes only.
    r2: {
      // POST preview · commit an import
      imports: apiPath("/model-hub/datasets/imports/"),
      // GET one import job
      importJob: (jobId) =>
        apiPath("/model-hub/datasets/imports/jobs/{job_id}/", {
          job_id: jobId,
        }),
      // GET · POST a dataset's saved import sources
      importSources: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/sources/", {
          dataset_id: datasetId,
        }),
      // PATCH · DELETE one saved source
      importSource: (datasetId, sourceId) =>
        apiPath("/model-hub/datasets/{dataset_id}/sources/{source_id}/", {
          dataset_id: datasetId,
          source_id: sourceId,
        }),
      // POST refresh one saved source
      importSourceRefresh: (datasetId, sourceId) =>
        apiPath(
          "/model-hub/datasets/{dataset_id}/sources/{source_id}/refresh/",
          { dataset_id: datasetId, source_id: sourceId },
        ),
      // POST I1 iterate a run on an experiment
      iterate: (experimentId) =>
        apiPath("/model-hub/experiments/v2/{experiment_id}/runs/", {
          experiment_id: experimentId,
        }),
      // POST quick test on one dataset row
      quickTests: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/quick-tests/", {
          dataset_id: datasetId,
        }),
      // GET · POST live code-run session control
      codeSession: (experimentId, runId) =>
        apiPath(
          "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/session/",
          {
            experiment_id: experimentId,
            run_id: runId,
          },
        ),
    },
    // Dataset versions: list, one version (read / tag / description), the
    // saved table of a version and its changes against another version.
    versions: {
      list: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/versions/", {
          dataset_id: datasetId,
        }),
      detail: (datasetId, versionId) =>
        apiPath("/model-hub/datasets/{dataset_id}/versions/{version_id}/", {
          dataset_id: datasetId,
          version_id: versionId,
        }),
      table: (datasetId, versionId) =>
        apiPath(
          "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/",
          { dataset_id: datasetId, version_id: versionId },
        ),
      changes: (datasetId, versionId) =>
        apiPath(
          "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/",
          { dataset_id: datasetId, version_id: versionId },
        ),
    },
    experimentRuns: {
      // GET every run of a dataset, uploaded ones included, newest first
      list: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/experiment-runs/", {
          dataset_id: datasetId,
        }),
      // GET a run's recorded items, with each one's error
      items: (runId) =>
        apiPath("/model-hub/experiment-runs/{run_id}/items/", {
          run_id: runId,
        }),
      traces: (runId) =>
        apiPath("/model-hub/experiment-runs/{run_id}/traces/", {
          run_id: runId,
        }),
    },
    // Served r4 routes only (src/api/develop/r4.js).
    r4: {
      connectMachines: apiPath("/model-hub/r4/connect/machines/"),
      runActivity: (runId) =>
        apiPath("/model-hub/r4/runs/{run_id}/activity/", { run_id: runId }),
      runControl: (runId) =>
        apiPath("/model-hub/r4/runs/{run_id}/control/", { run_id: runId }),
      runPaths: (runId) =>
        apiPath("/model-hub/r4/runs/{run_id}/paths/", { run_id: runId }),
      voiceSummary: (datasetId) =>
        apiPath("/model-hub/r4/datasets/{dataset_id}/voice-summary/", {
          dataset_id: datasetId,
        }),
    },
    // Dataset collaboration, review corrections, invites and public review links
    // (api/develop/row-collab.js, api/develop/review.js, api/develop/review-links.js).
    w4: {
      datasetComments: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/comments/", {
          dataset_id: datasetId,
        }),
      rowComments: (datasetId, rowId) =>
        apiPath("/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/", {
          dataset_id: datasetId,
          row_id: rowId,
        }),
      rowComment: (datasetId, rowId, commentId) =>
        apiPath(
          "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/{comment_id}/",
          {
            dataset_id: datasetId,
            row_id: rowId,
            comment_id: commentId,
          },
        ),
      assignments: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/assignments/", {
          dataset_id: datasetId,
        }),
      assignment: (datasetId, assignmentId) =>
        apiPath(
          "/model-hub/datasets/{dataset_id}/assignments/{assignment_id}/",
          {
            dataset_id: datasetId,
            assignment_id: assignmentId,
          },
        ),
      translate: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/translate/", {
          dataset_id: datasetId,
        }),
      corrections: (datasetId) =>
        apiPath("/model-hub/datasets/{dataset_id}/corrections/", {
          dataset_id: datasetId,
        }),
      correction: (datasetId, correctionId) =>
        apiPath(
          "/model-hub/datasets/{dataset_id}/corrections/{correction_id}/",
          {
            dataset_id: datasetId,
            correction_id: correctionId,
          },
        ),
      invites: (queueId) =>
        apiPath("/model-hub/annotation-queues/{queue_id}/invites/", {
          queue_id: queueId,
        }),
      invite: (queueId, inviteId) =>
        apiPath(
          "/model-hub/annotation-queues/{queue_id}/invites/{invite_id}/",
          {
            queue_id: queueId,
            invite_id: inviteId,
          },
        ),
      reviewLink: (token) =>
        apiPath("/model-hub/review-links/{token}/", { token }),
      reviewLinkItem: (token, itemId) =>
        apiPath("/model-hub/review-links/{token}/items/{item_id}/", {
          token,
          item_id: itemId,
        }),
    },
    // Run recording visibility mutations (sections/common/RecordRuns/NotRecordedLink.jsx).
    kh: {
      recordRun: (experimentId, runId) =>
        apiPath(
          "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/",
          {
            experiment_id: experimentId,
            run_id: runId,
          },
        ),
    },
    w7: {
      // Decision trees: POST create, GET · PATCH, Test on a row, a run's paths
      createDag: apiPath("/model-hub/eval-templates/create-dag/"),
      dag: (templateId) =>
        apiPath("/model-hub/eval-templates/{template_id}/dag/", {
          template_id: templateId,
        }),
      dagExecuteAdhoc: apiPath("/model-hub/eval-templates/dag/execute-adhoc/"),
      dagPaths: (templateId) =>
        apiPath("/model-hub/eval-templates/{template_id}/dag/paths/", {
          template_id: templateId,
        }),
      // A composite's read-only jury report
      compositeJury: (templateId) =>
        apiPath("/model-hub/eval-templates/{template_id}/composite/jury/", {
          template_id: templateId,
        }),
      // Remote scorers: create, GET · PATCH, Test on one row, Score a run,
      // the job's progress
      createRemote: apiPath("/model-hub/eval-templates/create-remote/"),
      remote: (templateId) =>
        apiPath("/model-hub/eval-templates/{template_id}/remote/", {
          template_id: templateId,
        }),
      remoteTest: apiPath("/model-hub/eval-templates/remote/test/"),
      remoteScoreRun: (templateId) =>
        apiPath("/model-hub/eval-templates/{template_id}/remote/score-run/", {
          template_id: templateId,
        }),
      remoteJob: (jobId) =>
        apiPath("/model-hub/eval-templates/remote/jobs/{job_id}/", {
          job_id: jobId,
        }),
      // Eval agreement and judge improvement (sections/evals/alignment/)
      agreement: (templateId) =>
        apiPath("/model-hub/eval-templates/{template_id}/agreement/", {
          template_id: templateId,
        }),
      improve: (templateId) =>
        apiPath("/model-hub/eval-templates/{template_id}/improve/", {
          template_id: templateId,
        }),
    },
  },
  stripe: {
    createCheckoutSession: apiPath("/usage/create-checkout-session/"),
    cancelSubscription: apiPath("/usage/cancel-subscription/"),
    subscriptionStatus: apiPath("/usage/subscription-status/"),
    subscriptionPlanStatus: apiPath("/usage/subscription-plans/"),
    pricingCardDetails: apiPath("/usage/pricing-card-details/"),
    createCustomPaymentCheckoutSession: apiPath(
      "/usage/create-custom-payment-checkout-session/",
    ),
    getWalletBalance: apiPath("/usage/get-wallet-balance/"),
    getCustomerInvoices: apiPath("/usage/get-customer-invoices/"),
    getBillingDetails: apiPath("/usage/get-billing-details/"),
    updateBillingDetails: apiPath("/usage/update-billing-details/"),
    getAPICallCount: apiPath("/usage/api-call-count/"),
    resendInvitationEmails: apiPath("/accounts/resend-invitation-emails/"),
    deleteUsers: apiPath("/accounts/delete-users/"),
    updateUser: apiPath("/accounts/update-user/"),
    getUserProfileDetails: apiPath("/accounts/get-user-profile-details/"),
    updateUserFullName: apiPath("/accounts/update-user-full-name/"),
    createBillingPortalSession: apiPath(
      "/usage/create-billing-portal-session/",
    ),
    createAutoRechargeSession: apiPath("/usage/create-auto-recharge-session/"),
    getLast4Digits: apiPath("/usage/get-last-four-digits/"),
    updateAutoReloadSettings: apiPath("/usage/update-auto-reload-settings/"),
    getAutoReloadSettings: apiPath("/usage/get-auto-reload-settings/"),
    downloadInvoice: apiPath("/usage/download-invoice/"),
  },
  project: {
    // Per-project run summary (Deployments list and Runs tab).
    runSummary: (projectId) =>
      apiPath("/tracer/project/{project_id}/run-summary/", {
        project_id: projectId,
      }),
    runSummaries: () => apiPath("/tracer/project/run-summary/"),
    // Automation rules of a project (project-automation-rules.jsx).
    automationRules: (projectId) =>
      apiPath("/model-hub/projects/{project_id}/automation-rules/", {
        project_id: projectId,
      }),
    automationRule: (projectId, id) =>
      apiPath("/model-hub/projects/{project_id}/automation-rules/{id}/", {
        project_id: projectId,
        id,
      }),
    automationRuleRun: (projectId, id) =>
      apiPath(
        "/model-hub/projects/{project_id}/automation-rules/{id}/evaluate/",
        { project_id: projectId, id },
      ),
    // Per-project OTLP trace forwarding (Owner or Admin).
    otlpForwarding: (projectId) =>
      apiPath("/tracer/project/{project_id}/otlp-forwarding/", {
        project_id: projectId,
      }),
    otlpForwardingTest: (projectId) =>
      apiPath("/tracer/project/{project_id}/otlp-forwarding/test/", {
        project_id: projectId,
      }),
    // Comments and @mentions on traces, spans and sessions.
    observeComments: {
      list: () => apiPath("/tracer/observe-comments/"),
      counts: () => apiPath("/tracer/observe-comments/counts/"),
      detail: (commentId) =>
        apiPath("/tracer/observe-comments/{comment_id}/", {
          comment_id: commentId,
        }),
    },
    embeddingProjection: () => apiPath("/tracer/embedding-projection/"),
    // Bulk export jobs and scheduled exports to a storage destination.
    createBulkExport: apiPath("/tracer/bulk-exports/"),
    bulkExportStatus: (jobId) =>
      apiPath("/tracer/bulk-exports/{job_id}/", {
        job_id: jobId,
      }),
    createExportSchedule: apiPath("/tracer/export-schedules/"),
    testExportScheduleConnection: apiPath(
      "/tracer/export-schedules/test-connection/",
    ),
    projectExperimentList: apiPath("/tracer/project/"),
    projectObserveList: apiPath("/tracer/project/list_projects/"),
    updateProject: apiPath("/tracer/project/update_project_name/"),
    projectSessionList: () => apiPath("/tracer/trace-session/list_sessions/"),
    projectSessionListExport: apiPath(
      "/tracer/trace-session/get_trace_session_export_data/",
    ),
    updateSessionListColumnVisibility: () =>
      apiPath("/tracer/project/update_project_session_config/"),
    traceSession: apiPath("/tracer/trace-session/"),
    scoreAnalytics: () => apiPath("/tracer/score-analytics/"),
    scoreOverview: () => apiPath("/tracer/score-analytics/overview/"),
    scoreWhere: () => apiPath("/tracer/score-analytics/where/"),
    scoreWritten: () => apiPath("/tracer/score-analytics/written/"),
    traceSessionQuery: (id) =>
      apiPath("/tracer/trace-session/{id}/query/", { id }),
    projectExperimentDetail: (projectId) =>
      apiPath("/tracer/project/{id}/", { id: projectId }),
    deleteObservePrototype: apiPath("/tracer/project/"),
    updateProjectName: () => apiPath("/tracer/project/update_project_name/"),
    projectExperimentRun: () => apiPath("/tracer/project-version/list_runs/"),
    updateProjectColumnVisibility: () =>
      apiPath("/tracer/project/update_project_config/"),
    updateProjectVersionColumnVisibility: () =>
      apiPath("/tracer/project-version/update_project_version_config/"),
    chooseWinner: () =>
      apiPath("/tracer/project-version/project_version_winner/"),
    deleteRuns: () => apiPath("/tracer/project-version/delete_runs/"),
    exportRuns: () => apiPath("/tracer/project-version/get_export_data/"),
    runListSearch: () =>
      apiPath("/tracer/project-version/get_project_version_ids/"),
    compareTraces: apiPath("/tracer/trace/compare_traces/"),
    getTrace: (traceId) => apiPath("/tracer/trace/{id}/", { id: traceId }),
    bookmarkTrace: (traceId) =>
      apiPath("/tracer/trace/{id}/bookmark/", { id: traceId }),
    getTraceList: () => apiPath("/tracer/trace/list_traces/"),
    getSpanList: () => apiPath("/tracer/observation-span/list_spans/"),
    getProjectById: (id) => apiPath("/tracer/project/{id}/", { id }),
    getProjectVersion: (runId) =>
      apiPath("/tracer/project-version/{id}/", { id: runId }),
    getProjectVersionInsight: () =>
      apiPath("/tracer/project-version/get_run_insights/"),
    createLabel: () => apiPath("/model-hub/annotations-labels/"),
    updateLabel: (id) => apiPath("/model-hub/annotations-labels/{id}/", { id }),
    deleteLabel: () =>
      apiPath("/tracer/observation-span/delete_annotation_label/"),
    getAnnotationLabels: () => apiPath("/model-hub/annotations-labels/"),
    saveAnnotationLabel: () =>
      apiPath("/tracer/project-version/add_annotations/"),
    getTraceIdByIndex: () => apiPath("/tracer/trace/get_trace_id_by_index/"),
    addAnnotationValues: () =>
      apiPath("/tracer/observation-span/add_annotations/"),
    getTraceIdByIndexObserve: (observeId) =>
      `${apiPath("/tracer/trace/get_trace_id_by_index_observe/")}?project_id=${observeId}`,
    getTraceIdByIndexSpansAsBase: () =>
      apiPath("/tracer/observation-span/get_trace_id_by_index_spans_as_base/"),
    getTraceIdByIndexSpansAsObserve: (observeId) =>
      `${apiPath("/tracer/observation-span/get_trace_id_by_index_spans_as_observe/")}?project_id=${observeId}`,
    addAnnotationValuesForSpan: () =>
      apiPath("/tracer/observation-span/add_annotations/"),
    submitObservationSpanFeedbackActionType: () =>
      apiPath("/tracer/observation-span/submit_feedback_action_type/"),
    getObservationSpan: (id) =>
      apiPath("/tracer/observation-span/{id}/", { id }),
    getObservationSpanLoading: (id) =>
      `${apiPath("/tracer/observation-span/retrieve_loading/")}?observation_span_id=${id}`,
    getTracesForObserveProject: () =>
      apiPath("/tracer/trace/list_traces_of_session/"),
    insightsConfigs: () => apiPath("/tracer/insights/configs/"),
    insightsConfig: (configId) =>
      apiPath("/tracer/insights/configs/{config_id}/", { config_id: configId }),
    insightsDraft: () => apiPath("/tracer/insights/draft/"),
    insightsPreview: () => apiPath("/tracer/insights/preview/"),
    insightsEstimate: () => apiPath("/tracer/insights/estimate/"),
    insightsRuns: () => apiPath("/tracer/insights/runs/"),
    insightsRun: (runId) =>
      apiPath("/tracer/insights/runs/{run_id}/", { run_id: runId }),
    insightsRunStop: (runId) =>
      apiPath("/tracer/insights/runs/{run_id}/stop/", { run_id: runId }),
    insightsRunUnits: (runId) =>
      apiPath("/tracer/insights/runs/{run_id}/units/", { run_id: runId }),
    insightsRunSlice: (runId) =>
      apiPath("/tracer/insights/runs/{run_id}/slice/", { run_id: runId }),
    insightsRunEvals: (runId) =>
      apiPath("/tracer/insights/runs/{run_id}/evals/", { run_id: runId }),
    insightsRunMedia: (runId) =>
      apiPath("/tracer/insights/runs/{run_id}/media/", { run_id: runId }),
    insightsRunAsk: (runId) =>
      apiPath("/tracer/insights/runs/{run_id}/ask/", { run_id: runId }),
    instantEvalRuns: () => apiPath("/tracer/instant-eval/runs/"),
    instantEvalRecent: () => apiPath("/tracer/instant-eval/recent/"),
    instantEvalEstimate: () => apiPath("/tracer/instant-eval/estimate/"),
    instantEvalStart: () => apiPath("/tracer/instant-eval/start/"),
    instantEvalSummary: () => apiPath("/tracer/instant-eval/summary/"),
    instantEvalRows: () => apiPath("/tracer/instant-eval/rows/"),
    instantEvalExport: () => apiPath("/tracer/instant-eval/export/"),
    instantEvalControl: () => apiPath("/tracer/instant-eval/control/"),
    getAgentGraph: () => apiPath("/tracer/trace/agent_graph/"),
    // Soft-deletes up to 1,000 of the project's traces; the body confirms
    // the count ({ trace_ids, confirm_count }).
    deleteTraces: (projectId) =>
      apiPath("/tracer/project/{project_id}/traces/delete/", {
        project_id: projectId,
      }),
    getTraceForObserveExport: apiPath("/tracer/trace/get_trace_export_data/"),
    getSpansForObserveProject: () =>
      apiPath("/tracer/observation-span/list_spans_observe/"),
    getSpansForObserveExport: apiPath(
      "/tracer/observation-span/get_spans_export_data/",
    ),
    getTraceProperties: apiPath("/tracer/trace/get_properties/"),
    getTraceEvals: () => apiPath("/tracer/trace/get_eval_names/"),
    getTraceErrorAnalysis: (id) =>
      apiPath("/tracer/trace-error-analysis/{trace_id}/", { trace_id: id }),
    getTraceGraphData: () => apiPath("/tracer/trace/get_graph_methods/"),
    getSessionGraphData: () =>
      apiPath("/tracer/trace-session/get_session_graph_data/"),
    getSessionFilterValues: () =>
      apiPath("/tracer/trace-session/get_session_filter_values/"),
    getSpanGraphData: () =>
      apiPath("/tracer/observation-span/get_graph_methods/"),
    getEvalTaskList: () => apiPath("/tracer/eval-task/list_eval_tasks/"),
    getEvalTasksWithProjectName: () =>
      apiPath("/tracer/eval-task/list_eval_tasks_with_project_name/"),
    markEvalsDeleted: () =>
      apiPath("/tracer/eval-task/mark_eval_tasks_deleted/"),
    updateEvalTask: (id) => apiPath("/tracer/eval-task/{id}/", { id: id }),
    listEvalsWithProject: () =>
      apiPath("/tracer/eval-task/list_eval_tasks_with_project_name/"),
    listProjects: () => apiPath("/tracer/project/list_project_ids/"),
    showCharts: () => apiPath("/tracer/project/get_graph_data/"),
    getMonitorList: () => apiPath("/tracer/user-alerts/list_monitors/"),
    duplicateMonitorList: () => apiPath("/tracer/user-alerts/duplicate/"),
    createMonitor: apiPath("/tracer/user-alerts/"),
    getEvalAttributeList: () =>
      apiPath("/tracer/observation-span/get_eval_attributes_list/"),
    submitFeedback: apiPath("/tracer/observation-span/submit_feedback/"),
    applySubmitFeedback: apiPath(
      "/tracer/observation-span/submit_feedback_action_type/",
    ),
    getEvalDetails: (observationSpanId, customEvalConfigId) =>
      `${apiPath("/tracer/observation-span/get_evaluation_details/")}?custom_eval_config_id=${customEvalConfigId}&observation_span_id=${observationSpanId}`,
    createEvalTask: () => apiPath("/tracer/eval-task/"),
    samplingPreview: () => apiPath("/tracer/eval-task/sampling_preview/"),
    samplingAudit: () => apiPath("/tracer/eval-task/sampling_audit/"),
    getEvalTaskDetails: (id) =>
      withQuery(apiPath("/tracer/eval-task/get_eval_details/"), {
        eval_id: id,
      }),
    patchEvalTask: () => apiPath("/tracer/eval-task/update_eval_task/"),
    getEvalTaskLogs: () => apiPath("/tracer/eval-task/get_eval_task_logs/"),
    getEvalTaskUsage: () => apiPath("/tracer/eval-task/get_usage/"),
    getSessionEvalLogs: (sessionId) =>
      apiPath("/tracer/trace-session/{id}/eval_logs/", { id: sessionId }),
    createEvalTaskConfig: () => apiPath("/tracer/custom-eval-config/"),
    updateEvalTaskConfig: (id) =>
      apiPath("/tracer/custom-eval-config/{id}/", { id: id }),
    getEvalTaskConfig: () =>
      apiPath("/tracer/custom-eval-config/list_custom_eval_configs/"),
    pauseEvalTask: (id) =>
      withQuery(apiPath("/tracer/eval-task/pause_eval_task/"), {
        eval_task_id: id,
      }),
    resumeEvalTask: (id) =>
      withQuery(apiPath("/tracer/eval-task/unpause_eval_task/"), {
        eval_task_id: id,
      }),
    getAnnotationsForSpanId: () =>
      apiPath("/tracer/trace-annotation/get_annotation_values/"),
    getObservationSpanField: apiPath(
      "/tracer/observation-span/get_observation_span_fields/",
    ),
    addExistingDataset: apiPath("/tracer/dataset/add_to_existing_dataset/"),
    addNewDataset: apiPath("/tracer/dataset/add_to_new_dataset/"),
    reRunTracerEvalutation: apiPath(
      "/tracer/custom-eval-config/run_evaluation/",
    ),
    getCodeBlockTracer: apiPath("/tracer/project/project_sdk_code/"),
    getEvalGraph: apiPath("/tracer/charts/fetch_graph/"),
    getSystemMetricList: apiPath("/tracer/project/fetch_system_metrics/"),
    getMonitorMetricOptions: apiPath("/tracer/user-alerts/metric-options/"),
    muteAlerts: apiPath("/tracer/user-alerts/bulk-mute/"),
    resolveAlerts: apiPath("/tracer/user-alert-logs/resolve/"),
    getAlertDetails: (alertId) =>
      apiPath("/tracer/user-alerts/{id}/details/", { id: alertId }),
    getAlertGraph: (alertId) =>
      apiPath("/tracer/user-alerts/{id}/graph/", { id: alertId }),
    getAlertGraphPreview: apiPath("/tracer/user-alerts/preview-graph/"),
    getUserExampleCode: () => apiPath("/tracer/users/get_code_example/"),
    getUsersList: () => apiPath("/tracer/users/"),
    getUserGraphData: () => apiPath("/tracer/project/get_user_graph_data/"),
    getUsersAggregateGraphData: () =>
      apiPath("/tracer/project/get_users_aggregate_graph_data/"),
    getUserMetrics: () => apiPath("/tracer/project/get_user_metrics/"),
    getCallLogs: apiPath("/tracer/trace/list_voice_calls/"),
    getVoiceCallDetail: apiPath("/tracer/trace/voice_call_detail/"),

    // replay sessions
    getEvalConfigs: apiPath("/tracer/replay-session/eval-configs/"),
    replaySession: apiPath("/tracer/replay-session/"),
    generateReplayScenarios: (id) =>
      apiPath("/tracer/replay-session/{id}/generate-scenario/", { id: id }),

    // Span Attribute Discovery (ClickHouse)
    spanAttributeKeys: () => apiPath("/api/traces/span-attribute-keys/"),
    spanAttributeValues: () => apiPath("/api/traces/span-attribute-values/"),
    spanAttributeDetail: () => apiPath("/api/traces/span-attribute-detail/"),
    clickhouseHealth: apiPath("/api/health/clickhouse/"),
  },
  row: {
    addRowSdk: apiPath("/model-hub/develops/add_rows_sdk/"),
  },
  misc: {
    uploadFile: apiPath("/model-hub/upload-file/"),
  },
  scenarios: {
    list: apiPath("/simulate/scenarios/"),
    getColumns: apiPath("/simulate/scenarios/get-columns/"),
    create: apiPath("/simulate/scenarios/create/"),
    detail: (id) =>
      apiPath("/simulate/scenarios/{scenario_id}/", { scenario_id: id }),
    edit: (id) =>
      apiPath("/simulate/scenarios/{scenario_id}/edit/", { scenario_id: id }),
    delete: (id) =>
      apiPath("/simulate/scenarios/{scenario_id}/delete/", { scenario_id: id }),
    addRowUsingAi: (scenarioId) =>
      apiPath("/simulate/scenarios/{scenario_id}/add-rows/", {
        scenario_id: scenarioId,
      }),
    addCols: (scenarioId) =>
      apiPath("/simulate/scenarios/{scenario_id}/add-columns/", {
        scenario_id: scenarioId,
      }),
  },
  simulatorAgents: {
    list: apiPath("/simulate/simulator-agents/"),
    create: apiPath("/simulate/simulator-agents/create/"),
    detail: (id) =>
      apiPath("/simulate/simulator-agents/{agent_id}/", { agent_id: id }),
    edit: (id) =>
      apiPath("/simulate/simulator-agents/{agent_id}/edit/", { agent_id: id }),
    delete: (id) =>
      apiPath("/simulate/simulator-agents/{agent_id}/delete/", {
        agent_id: id,
      }),
  },
  agentDefinitions: {
    list: apiPath("/simulate/agent-definitions/"),
    edit: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/edit/", {
        agent_id: id,
      }),
    create: apiPath("/simulate/agent-definitions/create/"),
    versions: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/versions/", {
        agent_id: id,
      }),
    versionDetail: (id, version) =>
      apiPath("/simulate/agent-definitions/{agent_id}/versions/{version_id}/", {
        agent_id: id,
        version_id: version,
      }),
    createVersion: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/versions/create/", {
        agent_id: id,
      }),
    getCallLogs: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/call-executions/",
        { agent_id: id, version_id: version },
      ),
    detail: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/", { agent_id: id }),
    runs: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/runs/", {
        agent_id: id,
      }),
    storedAgent: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/agent/",
        { agent_id: id, version_id: version },
      ),
    changeVersion: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/versions/change/", {
        agent_id: id,
      }),
    versionValues: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/values/",
        { agent_id: id, version_id: version },
      ),
    productionVersion: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/production/",
        { agent_id: id, version_id: version },
      ),
    retryVersion: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/retry/",
        { agent_id: id, version_id: version },
      ),
    discardVersion: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/discard/",
        { agent_id: id, version_id: version },
      ),
    restoreVersion: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/restore/",
        { agent_id: id, version_id: version },
      ),
    buildPreflight: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/build-preflight/", {
        agent_id: id,
      }),
    foundCheck: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/found-check/", {
        agent_id: id,
      }),
    scan: apiPath("/simulate/agents/scan/"),
    scanDetail: (id) =>
      apiPath("/simulate/agents/scan/{scan_id}/", { scan_id: id }),
    scanStop: (id) =>
      apiPath("/simulate/agents/scan/{scan_id}/stop/", { scan_id: id }),
    connect: apiPath("/simulate/agents/connect/"),
    connected: apiPath("/simulate/agents/connected/"),
    connectAvailability: apiPath("/simulate/agents/connect/availability/"),
    codeTree: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/tree/",
        { agent_id: id, version_id: version },
      ),
    codeFile: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/file/",
        { agent_id: id, version_id: version },
      ),
    codeChanges: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/changes/",
        { agent_id: id, version_id: version },
      ),
    codeCompare: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/compare/",
        { agent_id: id, version_id: version },
      ),
    codePatches: (id, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/compare/patches/",
        { agent_id: id, version_id: version },
      ),
    versionDiff: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/versions/diff/", {
        agent_id: id,
      }),
    environmentAgentPolicy: (environmentId) =>
      apiPath("/simulate/api/harness-environments/{id}/agent-policy/", {
        id: environmentId,
      }),
    delete: apiPath("/simulate/agent-definitions/"),
    deleteOne: (id) =>
      apiPath("/simulate/agent-definitions/{agent_id}/delete/", {
        agent_id: id,
      }),
    getTestAnalytics: (agent, version) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/eval-summary/",
        { agent_id: agent, version_id: version },
      ),
    observabilityProvider: (id) =>
      apiPath("/tracer/observability-provider/{id}/", { id }),
    verifyApiKey: apiPath("/tracer/observability-provider/verify_api_key/"),
    verifyAssistantId: apiPath(
      "/tracer/observability-provider/verify_assistant_id/",
    ),
    fetchAssistantFromProvider: apiPath(
      "/simulate/api/agent-definition-operations/fetch_assistant_from_provider/",
    ),
  },
  persona: {
    list: apiPath("/simulate/api/personas/"),
    create: apiPath("/simulate/api/personas/"),
    update: (id) => apiPath("/simulate/api/personas/{id}/", { id: id }),
    delete: (id) => apiPath("/simulate/api/personas/{id}/", { id: id }),
    duplicate: (id) =>
      apiPath("/simulate/api/personas/duplicate/{persona_id}/", {
        persona_id: id,
      }),
  },
  runTests: {
    list: apiPath("/simulate/run-tests/"),
    create: apiPath("/simulate/run-tests/create/"),
    validateLiveKitCredentials: apiPath(
      "/simulate/api/livekit/validate-credentials/",
    ),
    detail: (id) =>
      apiPath("/simulate/run-tests/{run_test_id}/", { run_test_id: id }),
    detailExecutions: (id) =>
      apiPath("/simulate/run-tests/{run_test_id}/executions/", {
        run_test_id: id,
      }),
    previewExecutions: (id) =>
      apiPath("/simulate/run-tests/{run_test_id}/preview-executions/", {
        run_test_id: id,
      }),
    detailScenarios: (id) =>
      apiPath("/simulate/run-tests/{run_test_id}/scenarios/", {
        run_test_id: id,
      }),
    runTest: (id) =>
      apiPath("/simulate/run-tests/{run_test_id}/execute/", {
        run_test_id: id,
      }),
    callExecutionDetail: (id) =>
      apiPath("/simulate/call-executions/{call_execution_id}/", {
        call_execution_id: id,
      }),
    callExecutionsByTestRunId: (id) =>
      apiPath("/simulate/run-tests/{run_test_id}/call-executions/", {
        run_test_id: id,
      }),
    callExecutionsExport: (id) =>
      withQuery(apiPath("/simulate/export/{item_id}/", { item_id: id }), {
        type: "runtest",
      }),
    executionDetailsExport: (id) =>
      withQuery(apiPath("/simulate/export/{item_id}/", { item_id: id }), {
        type: "testexecution",
      }),
    addEvals: (testId) =>
      apiPath("/simulate/run-tests/{run_test_id}/eval-configs/", {
        run_test_id: testId,
      }),
    deleteEvals: (testId, evalConfigId) =>
      apiPath(
        "/simulate/run-tests/{run_test_id}/eval-configs/{eval_config_id}/",
        { run_test_id: testId, eval_config_id: evalConfigId },
      ),
    updateTestRun: (testId) =>
      apiPath("/simulate/run-tests/{run_test_id}/components/", {
        run_test_id: testId,
      }),
    runEvals: (testId) =>
      apiPath("/simulate/run-tests/{run_test_id}/run-new-evals/", {
        run_test_id: testId,
      }),
    getConfiguredEvalTemplateConfig: (testId, evalConfigId) =>
      apiPath(
        "/simulate/run-tests/{run_test_id}/eval-configs/{eval_config_id}/get-structure/",
        { run_test_id: testId, eval_config_id: evalConfigId },
      ),
    updateSimulateEval: (testId, evalConfigId) =>
      apiPath(
        "/simulate/run-tests/{run_test_id}/eval-configs/{eval_config_id}/update/",
        { run_test_id: testId, eval_config_id: evalConfigId },
      ),
    getVoiceSDKCode: (testId) =>
      apiPath("/simulate/run-tests/{run_test_id}/sdk-code/", {
        run_test_id: testId,
      }),
    deleteSimulation: (testId) =>
      apiPath("/simulate/run-tests/{run_test_id}/delete-test-executions/", {
        run_test_id: testId,
      }),
    rerunSimulation: (testId) =>
      apiPath("/simulate/run-tests/{run_test_id}/rerun-test-executions/", {
        run_test_id: testId,
      }),
  },
  testExecutions: {
    previewCalls: (id) =>
      apiPath("/simulate/test-executions/{test_execution_id}/preview-calls/", {
        test_execution_id: id,
      }),
    callDetail: (id) =>
      apiPath("/simulate/call-executions/{call_execution_id}/", {
        call_execution_id: id,
      }),
    list: (id) =>
      apiPath("/simulate/test-executions/{test_execution_id}/", {
        test_execution_id: id,
      }),
    kpis: (id) =>
      apiPath("/simulate/test-executions/{test_execution_id}/kpis/", {
        test_execution_id: id,
      }),
    executionPerformanceSummary: (executionId) =>
      apiPath(
        "/simulate/test-executions/{test_execution_id}/performance-summary/",
        { test_execution_id: executionId },
      ),
    executionAnalytics: (testId) =>
      apiPath("/simulate/run-tests/{run_test_id}/eval-summary/", {
        run_test_id: testId,
      }),
    criticalIssue: (executionId) =>
      apiPath(
        "/simulate/test-executions/{test_execution_id}/eval-explanation-summary/",
        { test_execution_id: executionId },
      ),
    criticalIssueRefresh: (executionId) =>
      apiPath(
        "/simulate/test-executions/{test_execution_id}/eval-explanation-summary/refresh/",
        { test_execution_id: executionId },
      ),
    compareSummary: (testId) =>
      apiPath("/simulate/run-tests/{run_test_id}/eval-summary-comparison/", {
        run_test_id: testId,
      }),
    flowAnalysis: (executionId) =>
      apiPath(
        "/simulate/call-executions/{call_execution_id}/branch-analysis/",
        { call_execution_id: executionId },
      ),
    cancelExecution: (id) =>
      apiPath("/simulate/test-executions/{test_execution_id}/cancel/", {
        test_execution_id: id,
      }),
    rerunExecution: (id) =>
      apiPath("/simulate/test-executions/{test_execution_id}/rerun-calls/", {
        test_execution_id: id,
      }),
    getDetailLogs: (id) =>
      apiPath("/simulate/call-executions/{call_execution_id}/logs/", {
        call_execution_id: id,
      }),
    getErrorLocalizerTasks: (id) =>
      apiPath(
        "/simulate/call-executions/{call_execution_id}/error-localizer-tasks/",
        { call_execution_id: id },
      ),
    getOptimizerAnalysis: (id) =>
      apiPath(
        "/simulate/test-executions/{test_execution_id}/optimiser-analysis/",
        { test_execution_id: id },
      ),
    refreshOptimizerAnalysis: (id) =>
      apiPath(
        "/simulate/test-executions/{test_execution_id}/optimiser-analysis/refresh/",
        { test_execution_id: id },
      ),
    debugAnalysis: (id) =>
      apiPath("/simulate/test-executions/{test_execution_id}/debug-analysis/", {
        test_execution_id: id,
      }),
    compareExecutions: (id) =>
      apiPath(
        "/simulate/call-executions/{call_execution_id}/session-comparison/",
        { call_execution_id: id },
      ),
  },
  // Fix my agent v0. Functions only: apiPath throws until the backend's
  // paths are in the generated contract (yarn contracts:generate).
  agentFixRuns: {
    list: () => apiPath("/simulate/api/agent-fix-runs/"),
    launchOptions: () =>
      apiPath("/simulate/api/agent-fix-runs/launch-options/"),
    detail: (id) => apiPath("/simulate/api/agent-fix-runs/{id}/", { id }),
    stop: (id) => apiPath("/simulate/api/agent-fix-runs/{id}/stop/", { id }),
    retry: (id) => apiPath("/simulate/api/agent-fix-runs/{id}/retry/", { id }),
    notify: (id) =>
      apiPath("/simulate/api/agent-fix-runs/{id}/notify/", { id }),
    continueRun: (id) =>
      apiPath("/simulate/api/agent-fix-runs/{id}/continue/", { id }),
    recheck: (id) =>
      apiPath("/simulate/api/agent-fix-runs/{id}/recheck/", { id }),
    disposition: (id) =>
      apiPath("/simulate/api/agent-fix-runs/{id}/disposition/", { id }),
    makeDefault: (id, candidateId) =>
      apiPath(
        "/simulate/api/agent-fix-runs/{id}/candidates/{candidate_id}/make-default/",
        { id, candidate_id: candidateId },
      ),
    pullRequest: (id, candidateId) =>
      apiPath(
        "/simulate/api/agent-fix-runs/{id}/candidates/{candidate_id}/pull-request/",
        { id, candidate_id: candidateId },
      ),
    patch: (id, candidateId) =>
      apiPath(
        "/simulate/api/agent-fix-runs/{id}/candidates/{candidate_id}/patch/",
        { id, candidate_id: candidateId },
      ),
    // A person's own coding agent: the brief it fixes a run from, and an
    // attempt's verdict.
    codingAgentBrief: () =>
      apiPath("/simulate/api/agent-fix-runs/coding-agent-brief/"),
    verdict: (id) =>
      apiPath("/simulate/api/agent-fix-runs/{id}/verdict/", { id }),
    verifyOptions: () =>
      apiPath("/simulate/api/agent-fix-runs/verify-options/"),
    verifyChange: () => apiPath("/simulate/api/agent-fix-runs/verify-change/"),
  },
  // An epoch run from an Error Feed issue, before and after it launches.
  agentFixIssues: {
    list: () => apiPath("/simulate/api/agent-fix-issues/"),
    plan: () => apiPath("/simulate/api/agent-fix-issues/plan/"),
    detail: (id) => apiPath("/simulate/api/agent-fix-issues/{id}/", { id }),
    run: (id) => apiPath("/simulate/api/agent-fix-issues/{id}/run/", { id }),
    stop: (id) => apiPath("/simulate/api/agent-fix-issues/{id}/stop/", { id }),
  },
  runResultsV3: {
    calls: (id) =>
      apiPath("/simulate/v3/test-executions/{test_execution_id}/calls/", {
        test_execution_id: id,
      }),
    callDetail: (id) =>
      apiPath("/simulate/v3/call-executions/{call_execution_id}/", {
        call_execution_id: id,
      }),
    traces: (id) =>
      apiPath("/simulate/v3/test-executions/{test_execution_id}/traces/", {
        test_execution_id: id,
      }),
    analytics: (id) =>
      apiPath("/simulate/v3/test-executions/{test_execution_id}/analytics/", {
        test_execution_id: id,
      }),
    reliability: (id) =>
      apiPath("/simulate/v3/test-executions/{test_execution_id}/reliability/", {
        test_execution_id: id,
      }),
    export: (id) =>
      apiPath("/simulate/v3/test-executions/{test_execution_id}/export/", {
        test_execution_id: id,
      }),
    // Questions asked about a run's calls: list and launch, check, one ask,
    // and stop.
    asks: (id) =>
      apiPath("/simulate/v3/test-executions/{test_execution_id}/asks/", {
        test_execution_id: id,
      }),
    askCheck: (id) =>
      apiPath("/simulate/v3/test-executions/{test_execution_id}/asks/check/", {
        test_execution_id: id,
      }),
    // The evaluations an ask about this run can use, each input with the kind
    // the server proposes.
    askEvaluations: (id) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/asks/evaluations/",
        { test_execution_id: id },
      ),
    askDetail: (id, askId) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/asks/{ask_id}/",
        { test_execution_id: id, ask_id: askId },
      ),
    askStop: (id, askId) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/asks/{ask_id}/stop/",
        { test_execution_id: id, ask_id: askId },
      ),
    // Insights reports over a run's calls: saved reports, one report, a
    // preview, the price, a start, one report run, its calls, and a question.
    insightConfigs: (id) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/insights/configs/",
        { test_execution_id: id },
      ),
    insightConfig: (id, configId) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/insights/configs/{config_id}/",
        { test_execution_id: id, config_id: configId },
      ),
    insightPreview: (id) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/insights/preview/",
        { test_execution_id: id },
      ),
    insightEstimate: (id) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/insights/estimate/",
        { test_execution_id: id },
      ),
    insightRuns: (id) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/insights/runs/",
        { test_execution_id: id },
      ),
    insightRun: (id, runId) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/insights/runs/{run_id}/",
        { test_execution_id: id, run_id: runId },
      ),
    insightRunUnits: (id, runId) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/insights/runs/{run_id}/units/",
        { test_execution_id: id, run_id: runId },
      ),
    insightRunAsk: (id, runId) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/insights/runs/{run_id}/ask/",
        { test_execution_id: id, run_id: runId },
      ),
  },
  // Sandbox logs across build, run, trial, scan, preflight, and epoch surfaces.
  sandboxLogs: {
    job: (jobId) =>
      apiPath("/simulate/api/harness-jobs/{id}/logs/", { id: jobId }),
    environment: (envId) =>
      apiPath("/simulate/api/harness-environments/{id}/logs/", { id: envId }),
    run: (executionId) =>
      apiPath(
        "/simulate/v3/test-executions/{test_execution_id}/sandbox-logs/",
        {
          test_execution_id: executionId,
        },
      ),
    trial: (callExecutionId) =>
      apiPath(
        "/simulate/v3/call-executions/{call_execution_id}/sandbox-logs/",
        { call_execution_id: callExecutionId },
      ),
    scan: (scanId) =>
      apiPath("/simulate/agents/scan/{scan_id}/logs/", { scan_id: scanId }),
    agentVersion: (agentId, versionId) =>
      apiPath(
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/logs/",
        { agent_id: agentId, version_id: versionId },
      ),
    fixRun: (fixId) =>
      apiPath("/simulate/api/agent-fix-runs/{id}/logs/", { id: fixId }),
  },
  optimizeSimulate: {
    createOptimization: apiPath("/simulate/api/agent-prompt-optimiser/"),
    getOptimizationDetails: (id) =>
      apiPath("/simulate/api/agent-prompt-optimiser/{id}/", { id }),
    getOptimizationSteps: (id) =>
      apiPath("/simulate/api/agent-prompt-optimiser/{id}/steps/", { id: id }),
    getOptimizationGraph: (id) =>
      apiPath("/simulate/api/agent-prompt-optimiser/{id}/graph/", { id: id }),
    getTrailPrompts: (id, trialId) =>
      apiPath(
        "/simulate/api/agent-prompt-optimiser/{id}/trial/{trial_id}/prompt/",
        { id: id, trial_id: trialId },
      ),
    getTrialItems: (id, trialId) =>
      apiPath(
        "/simulate/api/agent-prompt-optimiser/{id}/trial/{trial_id}/scenarios/",
        { id: id, trial_id: trialId },
      ),
    getOptimizationRuns: () => apiPath("/simulate/api/agent-prompt-optimiser/"),
  },
  workspaces: {
    list: apiPath("/accounts/workspace/list/"),
    create: apiPath("/accounts/workspaces/"),
    switch: apiPath("/accounts/workspace/switch/"),
  },
  derivedMetrics: {
    list: apiPath("/tracer/derived-metrics/"),
    detail: (id) => apiPath("/tracer/derived-metrics/{id}/", { id }),
    validate: apiPath("/tracer/derived-metrics/validate/"),
    evaluators: apiPath("/tracer/derived-metrics/evaluators/"),
    capabilities: apiPath("/tracer/derived-metrics/capabilities/"),
    draftPreview: apiPath("/tracer/derived-metrics/preview/"),
    cancelDraftPreview: apiPath("/tracer/derived-metrics/preview/cancel/"),
    preview: (id) => apiPath("/tracer/derived-metrics/{id}/preview/", { id }),
    cancelPreview: (id) =>
      apiPath("/tracer/derived-metrics/{id}/preview/cancel/", { id }),
    kpi: (id) => apiPath("/tracer/derived-metrics/{id}/kpi/", { id }),
    trend: (id) => apiPath("/tracer/derived-metrics/{id}/trend/", { id }),
    drivers: (id) => apiPath("/tracer/derived-metrics/{id}/drivers/", { id }),
    history: (id) => apiPath("/tracer/derived-metrics/{id}/history/", { id }),
    fields: (id) => apiPath("/tracer/derived-metrics/{id}/fields/", { id }),
    unitValues: (id) =>
      apiPath("/tracer/derived-metrics/{id}/unit-values/", { id }),
    refresh: (id) => apiPath("/tracer/derived-metrics/{id}/refresh/", { id }),
    activate: (id) => apiPath("/tracer/derived-metrics/{id}/activate/", { id }),
    snapshots: (id) =>
      apiPath("/tracer/derived-metrics/{id}/snapshots/", { id }),
    snapshot: (id, snapshotId) =>
      apiPath("/tracer/derived-metrics/{id}/snapshots/{snapshot_id}/", {
        id,
        snapshot_id: snapshotId,
      }),
    // Legacy snapshot/run consumers remain intact until their own migration.
    runs: (id) => apiPath("/tracer/derived-metrics/{id}/runs/", { id }),
    run: (id) => apiPath("/tracer/derived-metric-runs/{id}/", { id }),
    results: (id) =>
      apiPath("/tracer/derived-metric-runs/{id}/results/", { id }),
    contributors: (id) =>
      apiPath("/tracer/derived-metric-runs/{id}/contributors/", { id }),
    recompute: (id) =>
      apiPath("/tracer/derived-metric-runs/{id}/recompute/", { id }),
  },
  dashboard: {
    list: apiPath("/tracer/dashboard/"),
    create: apiPath("/tracer/dashboard/"),
    detail: (id) => apiPath("/tracer/dashboard/{id}/", { id }),
    update: (id) => apiPath("/tracer/dashboard/{id}/", { id }),
    delete: (id) => apiPath("/tracer/dashboard/{id}/", { id }),
    query: apiPath("/tracer/dashboard/query/"),
    metrics: apiPath("/tracer/dashboard/metrics/"),
    filterValues: apiPath("/tracer/dashboard/filter_values/"),
    simulationAgents: apiPath("/tracer/dashboard/simulation-agents/"),
    resolveWorkspace: (id) =>
      apiPath("/tracer/dashboard/{id}/resolve-workspace/", { id }),
    widgets: (dashboardId) =>
      apiPath("/tracer/dashboard/{dashboard_pk}/widgets/", {
        dashboard_pk: dashboardId,
      }),
    widgetDetail: (dashboardId, widgetId) =>
      apiPath("/tracer/dashboard/{dashboard_pk}/widgets/{id}/", {
        dashboard_pk: dashboardId,
        id: widgetId,
      }),
    widgetQuery: (dashboardId, widgetId) =>
      apiPath("/tracer/dashboard/{dashboard_pk}/widgets/{id}/query/", {
        dashboard_pk: dashboardId,
        id: widgetId,
      }),
    widgetPreview: (dashboardId) =>
      apiPath("/tracer/dashboard/{dashboard_pk}/widgets/preview/", {
        dashboard_pk: dashboardId,
      }),
    widgetReorder: (dashboardId) =>
      apiPath("/tracer/dashboard/{dashboard_pk}/widgets/reorder/", {
        dashboard_pk: dashboardId,
      }),
    widgetDuplicate: (dashboardId, widgetId) =>
      apiPath("/tracer/dashboard/{dashboard_pk}/widgets/{id}/duplicate/", {
        dashboard_pk: dashboardId,
        id: widgetId,
      }),
  },
  savedViews: {
    list: apiPath("/tracer/saved-views/"),
    create: apiPath("/tracer/saved-views/"),
    detail: (id) => apiPath("/tracer/saved-views/{id}/", { id: id }),
    update: (id) => apiPath("/tracer/saved-views/{id}/", { id: id }),
    delete: (id) => apiPath("/tracer/saved-views/{id}/", { id: id }),
    duplicate: (id) =>
      apiPath("/tracer/saved-views/{id}/duplicate/", { id: id }),
    reorder: apiPath("/tracer/saved-views/reorder/"),
  },
  sharedLinks: {
    list: apiPath("/tracer/shared-links/"),
    create: apiPath("/tracer/shared-links/"),
    detail: (id) => apiPath("/tracer/shared-links/{id}/", { id: id }),
    update: (id) => apiPath("/tracer/shared-links/{id}/", { id: id }),
    delete: (id) => apiPath("/tracer/shared-links/{id}/", { id: id }),
    addAccess: (id) => apiPath("/tracer/shared-links/{id}/access/", { id: id }),
    removeAccess: (id, accessId) =>
      apiPath("/tracer/shared-links/{id}/access/{access_id}/", {
        id: id,
        access_id: accessId,
      }),
    resolve: (token) => apiPath("/tracer/shared/{token}/", { token: token }),
    issueSidebar: (token) =>
      apiPath("/tracer/shared/{token}/sidebar/", { token: token }),
    issueTrace: (token, traceId) =>
      apiPath("/tracer/shared/{token}/traces/{trace_id}/", {
        token: token,
        trace_id: traceId,
      }),
  },
  organizations: {
    list: apiPath("/accounts/organizations/"),
    switch: apiPath("/accounts/organizations/switch/"),
    current: apiPath("/accounts/organizations/current/"),
    create: apiPath("/accounts/organizations/new/"),
    update: apiPath("/accounts/organizations/update/"),
  },
  errorFeed: {
    alerts: {
      list: apiPath("/tracer/alerts/"),
      options: apiPath("/tracer/alerts/options/"),
      detail: (id) =>
        apiPath("/tracer/alerts/{kind}/{alert_id}/", {
          kind: "error_feed",
          alert_id: id,
        }),
      test: (id) =>
        apiPath("/tracer/alerts/error_feed/{alert_id}/test/", { alert_id: id }),
    },
    escalationSettings: apiPath("/tracer/feed/escalation-settings/"),
    list: apiPath("/tracer/feed/issues/"),
    stats: apiPath("/tracer/feed/issues/stats/"),
    detail: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/", { cluster_id: clusterId }),
    redirect: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/redirect/", {
        cluster_id: clusterId,
      }),
    update: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/", { cluster_id: clusterId }),
    overview: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/overview/", {
        cluster_id: clusterId,
      }),
    traces: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/traces/", {
        cluster_id: clusterId,
      }),
    trends: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/trends/", {
        cluster_id: clusterId,
      }),
    sidebar: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/sidebar/", {
        cluster_id: clusterId,
      }),
    rootCause: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/root-cause/", {
        cluster_id: clusterId,
      }),
    deepAnalysis: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/deep-analysis/", {
        cluster_id: clusterId,
      }),
    rcaTrace: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/rca-trace/", {
        cluster_id: clusterId,
      }),
    createLinearIssue: (clusterId) =>
      apiPath("/tracer/feed/issues/{cluster_id}/create-linear-issue/", {
        cluster_id: clusterId,
      }),
    linearTeams: apiPath("/tracer/feed/integrations/linear/teams/"),
  },
  promptSimulation: {
    scenarios: apiPath("/simulate/prompt-simulations/scenarios/"),
    simulations: (promptTemplateId) =>
      apiPath("/simulate/prompt-templates/{prompt_template_id}/simulations/", {
        prompt_template_id: promptTemplateId,
      }),
    detail: (promptTemplateId, runTestId) =>
      apiPath(
        "/simulate/prompt-templates/{prompt_template_id}/simulations/{run_test_id}/",
        { prompt_template_id: promptTemplateId, run_test_id: runTestId },
      ),
    execute: (promptTemplateId, runTestId) =>
      apiPath(
        "/simulate/prompt-templates/{prompt_template_id}/simulations/{run_test_id}/execute/",
        { prompt_template_id: promptTemplateId, run_test_id: runTestId },
      ),
  },
  gateway: {
    list: apiPath("/agentcc/gateways/"),
    detail: (id) => apiPath("/agentcc/gateways/{id}/", { id: id }),
    update: (id) => apiPath("/agentcc/gateways/{id}/", { id: id }),
    healthCheck: (id) =>
      apiPath("/agentcc/gateways/{id}/health_check/", { id: id }),
    config: (id) => apiPath("/agentcc/gateways/{id}/config/", { id: id }),
    providers: (id) => apiPath("/agentcc/gateways/{id}/providers/", { id: id }),
    reload: (id) => apiPath("/agentcc/gateways/{id}/reload/", { id: id }),
    updateConfig: (id) =>
      apiPath("/agentcc/gateways/{id}/update-config/", { id: id }),
    updateProvider: (id) =>
      apiPath("/agentcc/gateways/{id}/update-provider/", { id: id }),
    removeProvider: (id) =>
      apiPath("/agentcc/gateways/{id}/remove-provider/", { id: id }),
    testPlayground: (id) =>
      apiPath("/agentcc/gateways/{id}/test-playground/", { id: id }),
    testPlaygroundStream: (id) =>
      apiPath("/agentcc/gateways/{id}/test-playground-stream/", { id: id }),
    managedModels: apiPath("/agentcc/managed-models/"),
    managedModelsCatalog: apiPath("/agentcc/managed-models/catalog/"),
    toggleGuardrail: (id) =>
      apiPath("/agentcc/gateways/{id}/toggle-guardrail/", { id: id }),
    updateGuardrail: (id) =>
      apiPath("/agentcc/gateways/{id}/update-guardrail/", { id: id }),
    protectTemplates: apiPath("/agentcc/gateways/protect-templates/"),
    setBudget: (id) =>
      apiPath("/agentcc/gateways/{id}/set-budget/", { id: id }),
    removeBudget: (id) =>
      apiPath("/agentcc/gateways/{id}/remove-budget/", { id: id }),
    updateAlertChannel: (id) =>
      apiPath("/agentcc/gateways/{id}/update-alert-channel/", { id: id }),
    testAlertChannel: (id) =>
      apiPath("/agentcc/gateways/{id}/test-alert-channel/", { id: id }),
    mcpStatus: (id) =>
      apiPath("/agentcc/gateways/{id}/mcp-status/", { id: id }),
    mcpTools: (id) => apiPath("/agentcc/gateways/{id}/mcp-tools/", { id: id }),
    mcpServedTools: (id) =>
      apiPath("/agentcc/gateways/{id}/mcp-served-tools/", { id: id }),
    // Public RFC 8414 metadata of the MCP client OAuth server; the Universal
    // MCP dialog reads its authorize and token URLs for the Omega CLI command.
    mcpOAuthServerMetadata: uncontractedApiPath(
      "/agentcc/mcp-oauth/.well-known/openid-configuration",
    ),
    updateMcpServer: (id) =>
      apiPath("/agentcc/gateways/{id}/update-mcp-server/", { id: id }),
    removeMcpServer: (id) =>
      apiPath("/agentcc/gateways/{id}/remove-mcp-server/", { id: id }),
    updateMcpGuardrails: (id) =>
      apiPath("/agentcc/gateways/{id}/update-mcp-guardrails/", { id: id }),
    testMcpTool: (id) =>
      apiPath("/agentcc/gateways/{id}/test-mcp-tool/", { id: id }),
    mcpResources: (id) =>
      apiPath("/agentcc/gateways/{id}/mcp-resources/", { id: id }),
    mcpPrompts: (id) =>
      apiPath("/agentcc/gateways/{id}/mcp-prompts/", { id: id }),
    readMcpResource: (id) =>
      apiPath("/agentcc/gateways/{id}/mcp-resources/read/", { id: id }),
    getMcpPrompt: (id) =>
      apiPath("/agentcc/gateways/{id}/mcp-prompts/get/", { id: id }),
    mcpApprovals: apiPath("/agentcc/mcp/approvals/"),
    mcpApproval: (approvalId) =>
      apiPath("/agentcc/mcp/approvals/{approval_id}/", {
        approval_id: approvalId,
      }),
    mcpApprovalDetail: (approvalId) =>
      apiPath("/agentcc/mcp/approvals/{approval_id}/", {
        approval_id: approvalId,
      }),
    mcpApprovalDecision: (approvalId) =>
      apiPath("/agentcc/mcp/approvals/{approval_id}/decision/", {
        approval_id: approvalId,
      }),
    mcpToolCalls: apiPath("/agentcc/mcp/tool-calls/"),
    mcpToolCallsExport: apiPath("/agentcc/mcp/tool-calls/export/"),
    siemDestinations: apiPath("/agentcc/siem/destinations/"),
    siemTestConnection: apiPath("/agentcc/siem/destinations/test-connection/"),
    siemDestination: (id) =>
      apiPath("/agentcc/siem/destinations/{id}/", { id }),
    siemDeliveries: apiPath("/agentcc/siem/deliveries/"),
    siemRetryDelivery: (id) =>
      apiPath("/agentcc/siem/deliveries/{id}/retry/", { id }),
    siemDiscardDelivery: (id) =>
      apiPath("/agentcc/siem/deliveries/{id}/discard/", { id }),
    mcpToolCall: (pk) => apiPath("/agentcc/mcp/tool-calls/{id}/", { id: pk }),
    mcpConnections: apiPath("/agentcc/mcp/connect/"),
    mcpConnectionTools: (serverId) =>
      apiPath("/agentcc/mcp/connect/{server_id}/tools/", {
        server_id: serverId,
      }),
    mcpCredentials: apiPath("/agentcc/mcp/credentials/"),
    mcpCredential: (credentialId) =>
      apiPath("/agentcc/mcp/credentials/{credential_id}/", {
        credential_id: credentialId,
      }),
    mcpRotateCredential: (credentialId) =>
      apiPath("/agentcc/mcp/credentials/{credential_id}/rotate/", {
        credential_id: credentialId,
      }),
    mcpProbe: apiPath("/agentcc/mcp/probe/"),
    mcpRegistry: apiPath("/agentcc/mcp-registry/"),
    mcpRegistryEntry: (entryId) =>
      apiPath("/agentcc/mcp-registry/{entry_id}/", {
        entry_id: entryId,
      }),
    connectorCatalog: apiPath("/agentcc/connectors/catalog/"),
    connectorVirtualBundles: apiPath("/agentcc/connectors/virtual-bundles/"),
    connectorOAuthClients: apiPath("/agentcc/connectors/oauth-clients/"),
    connectorOAuthClient: (credentialId) =>
      apiPath("/agentcc/connectors/oauth-clients/{credential_id}/", {
        credential_id: credentialId,
      }),
    connectorWebhooks: (serverId) =>
      apiPath("/agentcc/connectors/servers/{server_id}/webhooks/", {
        server_id: serverId,
      }),
    connectorAdd: (appId) =>
      apiPath("/agentcc/connectors/apps/{app_id}/add/", {
        app_id: appId,
      }),
    connectorAddApp: (appId) =>
      apiPath("/agentcc/connectors/apps/{app_id}/add/", {
        app_id: appId,
      }),
    connectorConnection: (appId) =>
      apiPath("/agentcc/connectors/apps/{app_id}/connection/", {
        app_id: appId,
      }),
    connectorAppConnection: (appId) =>
      apiPath("/agentcc/connectors/apps/{app_id}/connection/", {
        app_id: appId,
      }),
    mcpAnalytics: (gatewayId) =>
      apiPath("/agentcc/gateways/{gateway_id}/mcp-analytics/", {
        gateway_id: gatewayId,
      }),
    mcpAnalyticsOrg: apiPath("/agentcc/mcp/analytics/"),
    accountPoolsAnalytics: apiPath("/agentcc/account-pools/analytics/"),
    apiKeys: apiPath("/agentcc/api-keys/"),
    createApiKey: apiPath("/agentcc/api-keys/"),
    apiKeyDetail: (id) => apiPath("/agentcc/api-keys/{id}/", { id: id }),
    updateApiKey: (id) => apiPath("/agentcc/api-keys/{id}/", { id: id }),
    revokeApiKey: (id) => apiPath("/agentcc/api-keys/{id}/revoke/", { id: id }),
    rotateApiKeySecret: (id) =>
      apiPath("/agentcc/api-keys/{id}/rotate-secret/", { id: id }),
    endApiKeyGracePeriod: (id) =>
      apiPath("/agentcc/api-keys/{id}/end-grace-period/", { id: id }),
    syncApiKeys: apiPath("/agentcc/api-keys/sync/"),
    // GET and PUT: what each agent key of the workspace may spend per period.
    workspaceAgentKeyPolicy: (workspaceId) =>
      apiPath(
        "/agentcc/mcp/service/workspaces/{workspace_id}/agent-key-policy/",
        { workspace_id: workspaceId },
      ),
    guardrailPolicies: apiPath("/agentcc/guardrail-policies/"),
    guardrailPolicyDetail: (id) =>
      apiPath("/agentcc/guardrail-policies/{id}/", { id: id }),
    applyGuardrailPolicy: (id) =>
      apiPath("/agentcc/guardrail-policies/{id}/apply/", { id: id }),
    syncGuardrailPolicies: apiPath("/agentcc/guardrail-policies/sync/"),
    requestLogs: apiPath("/agentcc/request-logs/"),
    requestLogDetail: (id) =>
      apiPath("/agentcc/request-logs/{id}/", { id: id }),
    requestLogSearch: apiPath("/agentcc/request-logs/search/"),
    requestLogMetadataValues: apiPath("/agentcc/request-logs/metadata-values/"),
    requestLogSessions: apiPath("/agentcc/request-logs/sessions/"),
    requestLogSessionDetail: (sessionId) =>
      apiPath("/agentcc/request-logs/sessions/{session_id}/", {
        session_id: sessionId,
      }),
    requestLogExport: apiPath("/agentcc/request-logs/export/"),
    requestLogVolume: apiPath("/agentcc/request-logs/volume/"),
    agentRuns: apiPath("/agentcc/agent-runs/"),
    agentRunSummary: apiPath("/agentcc/agent-runs/summary/"),
    analyticsOverview: apiPath("/agentcc/analytics/overview/"),
    analyticsUsage: apiPath("/agentcc/analytics/usage-timeseries/"),
    analyticsCost: apiPath("/agentcc/analytics/cost-breakdown/"),
    analyticsLatency: apiPath("/agentcc/analytics/latency-stats/"),
    analyticsErrors: apiPath("/agentcc/analytics/error-breakdown/"),
    analyticsModels: apiPath("/agentcc/analytics/model-comparison/"),
    managedCredits: apiPath("/agentcc/managed-credits/"),
    managedCreditEntries: apiPath("/agentcc/managed-credits/entries/"),
    managedCreditStatement: apiPath("/agentcc/managed-credits/statement/"),
    managedCreditCheckout: apiPath("/agentcc/managed-credits/checkout/"),
    managedCreditCheckoutStatus: (sessionId) =>
      apiPath("/agentcc/managed-credits/checkout/{session_id}/", {
        session_id: sessionId,
      }),
    managedCreditSettings: apiPath("/agentcc/managed-credits/settings/"),
    providerCredentialTest: (id) =>
      apiPath("/agentcc/provider-credentials/{id}/test/", { id: id }),
    providerCredentialRotate: (id) =>
      apiPath("/agentcc/provider-credentials/{id}/rotate/", { id: id }),
    orgConfig: {
      list: apiPath("/agentcc/org-configs/"),
      active: apiPath("/agentcc/org-configs/active/"),
      create: apiPath("/agentcc/org-configs/"),
      detail: (cfgId) => apiPath("/agentcc/org-configs/{id}/", { id: cfgId }),
      activate: (cfgId) =>
        apiPath("/agentcc/org-configs/{id}/activate/", { id: cfgId }),
      diff: (cfgId) =>
        apiPath("/agentcc/org-configs/{id}/diff/", { id: cfgId }),
    },
    webhooks: {
      list: apiPath("/agentcc/webhooks/"),
      create: apiPath("/agentcc/webhooks/"),
      detail: (id) => apiPath("/agentcc/webhooks/{id}/", { id: id }),
      update: (id) => apiPath("/agentcc/webhooks/{id}/", { id: id }),
      delete: (id) => apiPath("/agentcc/webhooks/{id}/", { id: id }),
      test: (id) => apiPath("/agentcc/webhooks/{id}/test/", { id: id }),
    },
    webhookEvents: {
      list: apiPath("/agentcc/webhook-events/"),
      detail: (id) => apiPath("/agentcc/webhook-events/{id}/", { id: id }),
      retry: (id) => apiPath("/agentcc/webhook-events/{id}/retry/", { id: id }),
    },
    guardrailFeedback: {
      list: apiPath("/agentcc/guardrail-feedback/"),
      create: apiPath("/agentcc/guardrail-feedback/"),
      detail: (id) => apiPath("/agentcc/guardrail-feedback/{id}/", { id: id }),
      summary: apiPath("/agentcc/guardrail-feedback/summary/"),
    },
    guardrailAnalytics: {
      overview: apiPath("/agentcc/analytics/guardrail-overview/"),
      rules: apiPath("/agentcc/analytics/guardrail-rules/"),
      trends: apiPath("/agentcc/analytics/guardrail-trends/"),
    },
    sessions: {
      list: apiPath("/agentcc/sessions/"),
      create: apiPath("/agentcc/sessions/"),
      detail: (id) => apiPath("/agentcc/sessions/{id}/", { id: id }),
      update: (id) => apiPath("/agentcc/sessions/{id}/", { id: id }),
      delete: (id) => apiPath("/agentcc/sessions/{id}/", { id: id }),
      close: (id) => apiPath("/agentcc/sessions/{id}/close/", { id: id }),
      requests: (id) => apiPath("/agentcc/sessions/{id}/requests/", { id: id }),
    },
    batch: {
      submit: (id) =>
        apiPath("/agentcc/gateways/{id}/submit-batch/", { id: id }),
      get: (id) => apiPath("/agentcc/gateways/{id}/get-batch/", { id: id }),
      cancel: (id) =>
        apiPath("/agentcc/gateways/{id}/cancel-batch/", { id: id }),
    },
    customProperties: {
      list: apiPath("/agentcc/custom-properties/"),
      create: apiPath("/agentcc/custom-properties/"),
      detail: (id) => apiPath("/agentcc/custom-properties/{id}/", { id: id }),
      update: (id) => apiPath("/agentcc/custom-properties/{id}/", { id: id }),
      delete: (id) => apiPath("/agentcc/custom-properties/{id}/", { id: id }),
      validate: apiPath("/agentcc/custom-properties/validate/"),
    },
    emailAlerts: {
      list: apiPath("/agentcc/email-alerts/"),
      create: apiPath("/agentcc/email-alerts/"),
      detail: (id) => apiPath("/agentcc/email-alerts/{id}/", { id: id }),
      update: (id) => apiPath("/agentcc/email-alerts/{id}/", { id: id }),
      delete: (id) => apiPath("/agentcc/email-alerts/{id}/", { id: id }),
      test: (id) => apiPath("/agentcc/email-alerts/{id}/test/", { id: id }),
    },
    shadowExperiments: {
      list: apiPath("/agentcc/shadow-experiments/"),
      create: apiPath("/agentcc/shadow-experiments/"),
      detail: (id) => apiPath("/agentcc/shadow-experiments/{id}/", { id: id }),
      update: (id) => apiPath("/agentcc/shadow-experiments/{id}/", { id: id }),
      delete: (id) => apiPath("/agentcc/shadow-experiments/{id}/", { id: id }),
      pause: (id) =>
        apiPath("/agentcc/shadow-experiments/{id}/pause/", { id: id }),
      resume: (id) =>
        apiPath("/agentcc/shadow-experiments/{id}/resume/", { id: id }),
      complete: (id) =>
        apiPath("/agentcc/shadow-experiments/{id}/complete/", { id: id }),
      stats: (id) =>
        apiPath("/agentcc/shadow-experiments/{id}/stats/", { id: id }),
    },
    shadowResults: {
      list: apiPath("/agentcc/shadow-results/"),
      detail: (id) => apiPath("/agentcc/shadow-results/{id}/", { id: id }),
    },
    providerCredentials: {
      fetchModels: apiPath("/agentcc/provider-credentials/fetch_models/"),
    },
  },
  integrations: {
    slack: {
      install: apiPath("/integrations/slack/install/"),
      channels: (id) =>
        apiPath("/integrations/connections/{connection_id}/slack/channels/", {
          connection_id: id,
        }),
    },
    github: {
      install: apiPath("/integrations/github/install/"),
      installComplete: apiPath("/integrations/github/install/complete/"),
      installRequest: apiPath("/integrations/github/install/request/"),
    },
    connections: {
      list: apiPath("/integrations/connections/"),
      create: apiPath("/integrations/connections/"),
      detail: (id) => apiPath("/integrations/connections/{id}/", { id: id }),
      update: (id) => apiPath("/integrations/connections/{id}/", { id: id }),
      delete: (id) => apiPath("/integrations/connections/{id}/", { id: id }),
      syncNow: (id) =>
        apiPath("/integrations/connections/{id}/sync_now/", { id: id }),
      pause: (id) =>
        apiPath("/integrations/connections/{id}/pause/", { id: id }),
      resume: (id) =>
        apiPath("/integrations/connections/{id}/resume/", { id: id }),
      repositories: (id) =>
        apiPath("/integrations/connections/{connection_id}/repositories/", {
          connection_id: id,
        }),
      branches: (id, repositoryId) =>
        apiPath(
          "/integrations/connections/{connection_id}/repositories/{repository_id}/branches/",
          { connection_id: id, repository_id: repositoryId },
        ),
    },
    validate: apiPath("/integrations/connections/validate/"),
    syncLogs: apiPath("/integrations/sync-logs/"),
    destinations: apiPath("/integrations/destinations/"),
  },
  webhooks: {
    endpoints: apiPath("/webhooks/endpoints/"),
    endpoint: (id) =>
      apiPath("/webhooks/endpoints/{endpoint_id}/", { endpoint_id: id }),
    enable: (id) =>
      apiPath("/webhooks/endpoints/{endpoint_id}/enable/", {
        endpoint_id: id,
      }),
    disable: (id) =>
      apiPath("/webhooks/endpoints/{endpoint_id}/disable/", {
        endpoint_id: id,
      }),
    resume: (id) =>
      apiPath("/webhooks/endpoints/{endpoint_id}/resume/", {
        endpoint_id: id,
      }),
    rotateSecret: (id) =>
      apiPath("/webhooks/endpoints/{endpoint_id}/rotate-secret/", {
        endpoint_id: id,
      }),
    revokePreviousSecret: (id) =>
      apiPath("/webhooks/endpoints/{endpoint_id}/revoke-previous-secret/", {
        endpoint_id: id,
      }),
    test: (id) =>
      apiPath("/webhooks/endpoints/{endpoint_id}/test/", { endpoint_id: id }),
    endpointDeliveries: (id) =>
      apiPath("/webhooks/endpoints/{endpoint_id}/deliveries/", {
        endpoint_id: id,
      }),
    activity: (id) =>
      apiPath("/webhooks/endpoints/{endpoint_id}/activity/", {
        endpoint_id: id,
      }),
    deliveries: apiPath("/webhooks/deliveries/"),
    delivery: (id) =>
      apiPath("/webhooks/deliveries/{delivery_id}/", { delivery_id: id }),
    redeliver: (id) =>
      apiPath("/webhooks/deliveries/{delivery_id}/redeliver/", {
        delivery_id: id,
      }),
    redeliverBulk: apiPath("/webhooks/deliveries/redeliver/"),
    preview: apiPath("/webhooks/preview/"),
    eventTypes: apiPath("/webhooks/event-types/"),
    egressIps: apiPath("/webhooks/egress-ips/"),
    policy: apiPath("/webhooks/policy/"),
    workspacePolicy: (workspaceId) =>
      apiPath("/webhooks/policy/workspace/{workspace_id}/", {
        workspace_id: workspaceId,
      }),
  },
  agentPlayground: {
    listGraphs: apiPath("/agent-playground/graphs/"),
    createGraph: apiPath("/agent-playground/graphs/"),
    createGraphFromTrace: apiPath("/agent-playground/graphs/from-trace/"),
    deleteGraphs: apiPath("/agent-playground/graphs/delete/"),
    graphDetail: (id) => apiPath("/agent-playground/graphs/{id}/", { id: id }),
    updateGraph: (id) => apiPath("/agent-playground/graphs/{id}/", { id: id }),
    graphVersions: (id) =>
      apiPath("/agent-playground/graphs/{id}/versions/", { id: id }),
    nodeTemplates: apiPath("/agent-playground/node-templates/"),
    versionDetail: (graphId, versionId) =>
      apiPath("/agent-playground/graphs/{id}/versions/{version_id}/", {
        id: graphId,
        version_id: versionId,
      }),
    referenceableGraphs: (id) =>
      apiPath("/agent-playground/graphs/{id}/referenceable-graphs/", {
        id: id,
      }),
    activateVersion: (graphId, versionId) =>
      apiPath("/agent-playground/graphs/{id}/versions/{version_id}/activate/", {
        id: graphId,
        version_id: versionId,
      }),
    graphDataset: (graphId, versionId) =>
      withQuery(
        apiPath("/agent-playground/graphs/{graph_id}/dataset/", {
          graph_id: graphId,
        }),
        {
          version_id: versionId,
        },
      ),
    datasetCell: (graphId, cellId) =>
      apiPath("/agent-playground/graphs/{graph_id}/dataset/cells/{cell_id}/", {
        graph_id: graphId,
        cell_id: cellId,
      }),
    executeDataset: (graphId) =>
      apiPath("/agent-playground/graphs/{graph_id}/dataset/execute/", {
        graph_id: graphId,
      }),
    executionDetail: (graphId, executionId) =>
      apiPath(
        "/agent-playground/graphs/{graph_id}/executions/{execution_id}/",
        { graph_id: graphId, execution_id: executionId },
      ),
    nodeExecutionDetail: (executionId, nodeExecutionId) =>
      apiPath(
        "/agent-playground/executions/{execution_id}/nodes/{node_execution_id}/",
        { execution_id: executionId, node_execution_id: nodeExecutionId },
      ),
    graphExecutions: (graphId) =>
      apiPath("/agent-playground/graphs/{graph_id}/executions/", {
        graph_id: graphId,
      }),
    addNode: (graphId, versionId) =>
      apiPath("/agent-playground/graphs/{id}/versions/{version_id}/nodes/", {
        id: graphId,
        version_id: versionId,
      }),
    updateNode: (graphId, versionId, nodeId) =>
      apiPath(
        "/agent-playground/graphs/{id}/versions/{version_id}/nodes/{node_id}/",
        { id: graphId, version_id: versionId, node_id: nodeId },
      ),
    updatePort: (graphId, versionId, portId) =>
      apiPath(
        "/agent-playground/graphs/{id}/versions/{version_id}/ports/{port_id}/",
        { id: graphId, version_id: versionId, port_id: portId },
      ),
    getNodeDetail: (graphId, versionId, nodeId) =>
      apiPath(
        "/agent-playground/graphs/{id}/versions/{version_id}/nodes/{node_id}/",
        { id: graphId, version_id: versionId, node_id: nodeId },
      ),
    createConnection: (graphId, versionId) =>
      apiPath(
        "/agent-playground/graphs/{id}/versions/{version_id}/node-connections/",
        { id: graphId, version_id: versionId },
      ),
    deleteConnection: (graphId, versionId, connectionId) =>
      apiPath(
        "/agent-playground/graphs/{id}/versions/{version_id}/node-connections/{nc_id}/",
        { id: graphId, version_id: versionId, nc_id: connectionId },
      ),
    deleteNode: (graphId, versionId, nodeId) =>
      apiPath(
        "/agent-playground/graphs/{id}/versions/{version_id}/nodes/{node_id}/",
        { id: graphId, version_id: versionId, node_id: nodeId },
      ),
    possibleEdgeMappings: (graphId, versionId, nodeId) =>
      apiPath(
        "/agent-playground/graphs/{id}/versions/{version_id}/nodes/{node_id}/possible-edge-mappings/",
        { id: graphId, version_id: versionId, node_id: nodeId },
      ),
    testNode: (graphId, versionId, nodeId) =>
      apiPath(
        "/agent-playground/graphs/{id}/versions/{version_id}/nodes/{node_id}/test/",
        { id: graphId, version_id: versionId, node_id: nodeId },
      ),
    testRunCodeNode: (graphId, versionId, nodeId) =>
      apiPath(
        "/agent-playground/graphs/{id}/versions/{version_id}/nodes/{node_id}/test-run/",
        { id: graphId, version_id: versionId, node_id: nodeId },
      ),
  },
  mcp: {
    config: apiPath("/mcp/config/"),
    toolGroups: apiPath("/mcp/config/tool-groups/"),
    sessions: apiPath("/mcp/sessions/"),
    tools: apiPath("/mcp/internal/tools/"),
    oauth: {
      authorize: apiPath("/mcp/oauth/authorize/"),
      consent: apiPath("/mcp/oauth/consent/"),
      approveInfo: apiPath("/mcp/oauth/approve-info/"),
      approve: apiPath("/mcp/oauth/approve/"),
    },
  },
  twoFactor: {
    status: apiPath("/accounts/2fa/status/"),
    totp: {
      setup: apiPath("/accounts/2fa/totp/setup/"),
      confirm: apiPath("/accounts/2fa/totp/confirm/"),
      disable: apiPath("/accounts/2fa/totp/"),
    },
    verify: {
      totp: apiPath("/accounts/2fa/verify/totp/"),
      recovery: apiPath("/accounts/2fa/verify/recovery/"),
      passkeyOptions: apiPath("/accounts/2fa/verify/passkey/options/"),
      passkey: apiPath("/accounts/2fa/verify/passkey/"),
    },
    recoveryCodes: {
      count: apiPath("/accounts/2fa/recovery-codes/"),
      regenerate: apiPath("/accounts/2fa/recovery-codes/regenerate/"),
    },
  },
  passkey: {
    list: apiPath("/accounts/passkeys/"),
    registerOptions: apiPath("/accounts/passkey/register/options/"),
    registerVerify: apiPath("/accounts/passkey/register/verify/"),
    detail: (id) => apiPath("/accounts/passkeys/{id}/", { id: id }),
    authenticateOptions: apiPath("/accounts/passkey/authenticate/options/"),
    authenticateVerify: apiPath("/accounts/passkey/authenticate/verify/"),
  },
  orgPolicy: {
    twoFactor: apiPath("/accounts/organization/2fa-policy/"),
    affectedKeys: apiPath("/accounts/organization/2fa-policy/affected-keys/"),
  },
  // Functions: these paths join the generated contract when it next
  // regenerates, and apiPath throws for a path it does not list yet.
  credentialsSinceInvite: {
    list: () => apiPath("/accounts/credentials-since-invite/"),
    revoke: () => apiPath("/accounts/credentials-since-invite/revoke/"),
    revokeAll: () => apiPath("/accounts/credentials-since-invite/revoke-all/"),
  },
  falconAI: {
    conversations: apiPath("/falcon-ai/conversations/"),
    conversation: (id) =>
      apiPath("/falcon-ai/conversations/{conversation_id}/", {
        conversation_id: id,
      }),
    feedback: (id) =>
      apiPath("/falcon-ai/messages/{message_id}/feedback/", { message_id: id }),
    connectors: apiPath("/falcon-ai/mcp-connectors/"),
    connector: (id) =>
      apiPath("/falcon-ai/mcp-connectors/{connector_id}/", {
        connector_id: id,
      }),
    connectorDiscover: (id) =>
      apiPath("/falcon-ai/mcp-connectors/{connector_id}/discover/", {
        connector_id: id,
      }),
    connectorTest: (id) =>
      apiPath("/falcon-ai/mcp-connectors/{connector_id}/test/", {
        connector_id: id,
      }),
    connectorTools: (id) =>
      apiPath("/falcon-ai/mcp-connectors/{connector_id}/tools/", {
        connector_id: id,
      }),
    connectorAuth: (id) =>
      apiPath("/falcon-ai/mcp-connectors/{connector_id}/authenticate/", {
        connector_id: id,
      }),
    skills: apiPath("/falcon-ai/skills/"),
    skill: (id) => apiPath("/falcon-ai/skills/{skill_id}/", { skill_id: id }),
    fileUpload: apiPath("/falcon-ai/files/upload/"),
    quickAnalysis: apiPath("/falcon-ai/quick-analysis/"),
  },
  imagineAnalysis: {
    trigger: apiPath("/tracer/imagine-analysis/"),
    poll: apiPath("/tracer/imagine-analysis/"),
  },
};

// One shared, contracted projection for page, detail and cohort evidence.
export function traceSkillsEndpoint() {
  return apiPath("/tracer/trace/skill-projection/");
}

export function createQueryString(params) {
  return Object.keys(params)
    .filter((key) => params[key] != undefined) // Only add params which are not undefined
    .map(
      (key) => encodeURIComponent(key) + "=" + encodeURIComponent(params[key]),
    ) // Encode keys and values
    .join("&"); // Join them into a string
}
