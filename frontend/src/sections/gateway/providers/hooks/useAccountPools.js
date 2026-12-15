import { useCallback, useEffect, useState } from "react";
import { apiPath, uncontractedApiPath } from "src/api/contracts/api-surface";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";

export const ACCOUNT_POOLS_BASE = "/agentcc/account-pools";
export const ACCOUNT_POOLS_QUERY_KEY = ["gateway", "account-pools"];
export const ACCOUNT_POOL_MODELS_QUERY_KEY = ["gateway", "account-pools", "models"];
export const ACCOUNT_POOL_HEALTH_QUERY_KEY = ["gateway", "account-pools", "health"];

const POOL_REQUEST_CONFIG = {
  timeout: 20000,
  meta: { errorHandled: true },
};

// Discovery from model pickers across the app is best-effort: a gateway 401
// there must never start the FA session refresh/logout path in the axios
// interceptor, which skips requests already marked `_retry`.
const SILENT_POOL_REQUEST_CONFIG = { ...POOL_REQUEST_CONFIG, _retry: true };

const poolConfig = (silent) =>
  silent ? SILENT_POOL_REQUEST_CONFIG : POOL_REQUEST_CONFIG;

function isPrivateOrBlockedHost(hostname) {
  const host = String(hostname || "").trim().toLowerCase().replace(/^\[|\]$/g, "").replace(/\.$/, "");
  if (!host) return true;
  if (host === "metadata.google.internal" || host === "0.0.0.0" || host === "::") {
    return true;
  }
  if (/^10\./.test(host) || /^192\.168\./.test(host) || /^169\.254\./.test(host)) {
    return true;
  }
  const m172 = /^172\.(\d+)\./.exec(host);
  if (m172 && Number(m172[1]) >= 16 && Number(m172[1]) <= 31) {
    return true;
  }
  return false;
}

export function isLoopbackHostname(hostname) {
  const host = String(hostname || "").trim().toLowerCase().replace(/^\[|\]$/g, "").replace(/\.$/, "");
  return (
    host === "localhost" ||
    host.endsWith(".localhost") ||
    host === "127.0.0.1" ||
    host === "::1"
  );
}

/**
 * Validates whether a browser OAuth redirect_uri can be used for subscription sign-in.
 * Mirrors gateway isSafeOAuthRedirectURI: allows https on public hosts and http/https
 * on loopback (localhost / 127.0.0.1 / ::1) per RFC 8252 §7.3; rejects plain http on
 * private/LAN/public hosts and non-HTTP schemes.
 */
export function isBrowserOAuthCallbackSupported(uri) {
  const raw = String(uri || "").trim();
  if (!raw) return false;
  try {
    const parsed = new URL(raw);
    const protocol = parsed.protocol.toLowerCase();
    if (protocol !== "https:" && protocol !== "http:") return false;
    if (!parsed.hostname) return false;
    if (isLoopbackHostname(parsed.hostname)) return true;
    if (protocol !== "https:") return false;
    return !isPrivateOrBlockedHost(parsed.hostname);
  } catch {
    return false;
  }
}

export function extractPoolError(err, fallback = "Account pool request failed") {
  const code = String(
    err?.error?.code || err?.response?.data?.error?.code || "",
  ).toLowerCase();
  const raw = String(
    err?.error?.message ||
      err?.response?.data?.error?.message ||
      err?.message ||
      "",
  ).trim();
  const lowered = raw.toLowerCase();

  if (code === "oauth_client_not_configured") {
    return "Workspace OAuth client is not configured yet. Add a Custom OAuth Client below before signing in.";
  }
  if (
    lowered.includes("redirect_uri") &&
    (lowered.includes("https") || lowered.includes("public host"))
  ) {
    return "Browser OAuth sign-in requires a public HTTPS HOST_API (or localhost). Configure HTTPS for HOST_API, use OpenAI Codex manual sign-in, or connect via Terminal / CLI.";
  }
  if (lowered.startsWith("invalid input:")) {
    const cleaned = raw.slice("invalid input:".length).trim();
    if (!cleaned) return fallback;
    return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
  }
  return raw || fallback;
}

// `queryClient` lets callers outside a QueryClientProvider pass an inert
// client (react-query v5's optional second argument).
export function useAccountPools({ enabled = true, silent = false, queryClient } = {}) {
  return useQuery(
    {
      queryKey: ACCOUNT_POOLS_QUERY_KEY,
      queryFn: async () => {
        const res = await axios.get(
          apiPath("/agentcc/account-pools/").replace(/\/$/, ""),
          poolConfig(silent),
        );
        return res?.data ?? res;
      },
      enabled,
      staleTime: 10000,
      retry: 1,
      meta: { errorHandled: true },
    },
    queryClient,
  );
}

export function useAccountPoolModels({ enabled = true, silent = false, queryClient } = {}) {
  return useQuery(
    {
      queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY,
      queryFn: async () => {
        const res = await axios.get(
          uncontractedApiPath("/agentcc/account-pools/models"),
          poolConfig(silent),
        );
        return res?.data ?? res;
      },
      enabled,
      staleTime: 15000,
      retry: 1,
      meta: { errorHandled: true },
    },
    queryClient,
  );
}

/** One real Connected Account test run (see testConnectedModel). */
export async function postPoolTestRun(body, { signal } = {}) {
  return axios.post(
    uncontractedApiPath("/agentcc/account-pools/test"),
    body,
    {
    ...SILENT_POOL_REQUEST_CONFIG,
    signal,
  });
}

export function useCreatePoolAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload) => {
      const res = await axios.post(
        apiPath("/agentcc/account-pools/").replace(/\/$/, ""),
        payload,
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY });
    },
  });
}

export function useUpdatePoolAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, patch }) => {
      const res = await axios.patch(
        apiPath("/agentcc/account-pools/{account_id}/", {
          account_id: id,
        }).replace(/\/$/, ""),
        patch,
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY });
    },
  });
}

export function useDeletePoolAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id) => {
      const res = await axios.delete(
        apiPath("/agentcc/account-pools/{account_id}/", {
          account_id: id,
        }).replace(/\/$/, ""),
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY });
    },
  });
}

export function useStartPoolOAuth() {
  return useMutation({
    mutationFn: async (payload) => {
      const res = await axios.post(
        apiPath("/agentcc/account-pools/oauth/start/").replace(/\/$/, ""),
        payload,
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
  });
}

export function useExchangePoolOAuth() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload) => {
      const res = await axios.post(
        apiPath("/agentcc/account-pools/oauth/exchange/").replace(/\/$/, ""),
        payload,
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY });
    },
  });
}

export function useRefreshPoolOAuth() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id) => {
      const res = await axios.post(
        apiPath("/agentcc/account-pools/{account_id}/oauth/refresh/", {
          account_id: id,
        }).replace(/\/$/, ""),
        {},
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY });
    },
  });
}

export function useSaveOAuthClientConfig() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload) => {
      const res = await axios.post(
        apiPath("/agentcc/account-pools/oauth/client-config/").replace(/\/$/, ""),
        payload,
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
    },
  });
}

export function useUpdatePoolPolicy() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload) => {
      const res = await axios.post(
        apiPath("/agentcc/account-pools/policy/").replace(/\/$/, ""),
        payload,
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY });
    },
  });
}

export function useRefreshPoolModels() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async () => {
      const res = await axios.post(
        uncontractedApiPath("/agentcc/account-pools/models/refresh"),
        {},
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY });
    },
  });
}


export default function useAccountPoolsState() {
  const [accounts, setAccounts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const fetchAccounts = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const { data } = await axios.get(apiPath("/agentcc/account-pools/"));
      setAccounts(Array.isArray(data?.accounts) ? data.accounts : []);
    } catch (err) {
      setError(err?.error?.message || err?.message || "Failed to load connected accounts.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAccounts();
  }, [fetchAccounts]);

  const startOAuth = useCallback(async ({ provider, label, scope = "personal", redirectUri }) => {
    const { data } = await axios.post(apiPath("/agentcc/account-pools/oauth/start/"), {
      provider,
      label,
      scope,
      redirect_uri: redirectUri || `${window.location.origin}/dashboard/gateway/accounts`,
    });
    return data;
  }, []);

  const togglePaused = useCallback(
    async (accountId, paused) => {
      await axios.patch(
        apiPath("/agentcc/account-pools/{account_id}/", { account_id: accountId }),
        { paused },
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const refreshOAuth = useCallback(
    async (accountId) => {
      await axios.post(
        apiPath("/agentcc/account-pools/{account_id}/oauth/refresh/", { account_id: accountId }),
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const updateAccount = useCallback(
    async (accountId, patch) => {
      await axios.patch(
        apiPath("/agentcc/account-pools/{account_id}/", { account_id: accountId }),
        patch,
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const saveOAuthClient = useCallback(async (config) => {
    const { data } = await axios.put(apiPath("/agentcc/account-pools/oauth/client-config/"), config);
    return data;
  }, []);

  const removeAccount = useCallback(
    async (accountId) => {
      await axios.delete(
        apiPath("/agentcc/account-pools/{account_id}/", { account_id: accountId }),
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  return {
    accounts,
    loading,
    error,
    refetch: fetchAccounts,
    startOAuth,
    togglePaused,
    updateAccount,
    saveOAuthClient,
    refreshOAuth,
    removeAccount,
  };
}
