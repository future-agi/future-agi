import { useCallback, useEffect, useState } from "react";
import { apiPath, uncontractedApiPath } from "src/api/contracts/api-surface";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import {
  extractPoolError,
  hasSavedOAuthClient,
  isBrowserOAuthCallbackSupported,
  isLoopbackHostname,
  normalizeOAuthProviderId,
  parseOAuthCallbackInput,
} from "../accountPoolOAuthUtils";

export const ACCOUNT_POOLS_BASE = "/agentcc/account-pools";
// Pool model discovery (/account-pools/models, /models/refresh) is not registered on dev
// until tracked gateway backend endpoints (#11723) land; gate requests cleanly to avoid 405 Method Not Allowed.
export const POOL_MODELS_ROUTES_AVAILABLE = false;
export const ACCOUNT_POOLS_QUERY_KEY = ["gateway", "account-pools"];
export const ACCOUNT_POOL_MODELS_QUERY_KEY = [
  "gateway",
  "account-pools",
  "models",
];
export const ACCOUNT_POOL_HEALTH_QUERY_KEY = [
  "gateway",
  "account-pools",
  "health",
];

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

export {
  extractPoolError,
  hasSavedOAuthClient,
  isBrowserOAuthCallbackSupported,
  isLoopbackHostname,
  normalizeOAuthProviderId,
  parseOAuthCallbackInput,
};

// `queryClient` lets callers outside a QueryClientProvider pass an inert
// client (react-query v5's optional second argument).
export function useAccountPools({
  enabled = true,
  silent = false,
  queryClient,
} = {}) {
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

export function useAccountPoolModels({
  enabled = POOL_MODELS_ROUTES_AVAILABLE,
  silent = false,
  queryClient,
} = {}) {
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
      enabled: POOL_MODELS_ROUTES_AVAILABLE && Boolean(enabled),
      staleTime: 15000,
      retry: 1,
      meta: { errorHandled: true },
    },
    queryClient,
  );
}

/** One real Connected Account test run (see testConnectedModel). */
export async function postPoolTestRun(body, { signal } = {}) {
  return axios.post(uncontractedApiPath("/agentcc/account-pools/test"), body, {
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
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY,
      });
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY,
      });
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
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY,
      });
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY,
      });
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
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY,
      });
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY,
      });
    },
  });
}

export function useStartPoolOAuth() {
  return useMutation({
    mutationFn: async (payload) => {
      const res = await axios.post(
        apiPath("/agentcc/account-pools/oauth/start/").replace(/\/$/, ""),
        payload,
        { ...POOL_REQUEST_CONFIG, withCredentials: true },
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
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY,
      });
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY,
      });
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
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY,
      });
    },
  });
}

export function useSaveOAuthClientConfig() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload) => {
      const res = await axios.put(
        apiPath("/agentcc/account-pools/oauth/client-config/").replace(
          /\/$/,
          "",
        ),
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
      const res = await axios.put(
        apiPath("/agentcc/account-pools/policy/").replace(/\/$/, ""),
        payload,
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY,
      });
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
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_MODELS_QUERY_KEY,
      });
      queryClient.invalidateQueries({
        queryKey: ACCOUNT_POOL_HEALTH_QUERY_KEY,
      });
    },
  });
}

export default function useAccountPoolsState() {
  const [accounts, setAccounts] = useState([]);
  const [oauthProviders, setOAuthProviders] = useState([]);
  const [codexSubscriptionEnabled, setCodexSubscriptionEnabled] =
    useState(false);
  const [codexOAuthConfigured, setCodexOAuthConfigured] = useState(false);
  const [oauthClientConfigs, setOauthClientConfigs] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const fetchAccounts = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const { data } = await axios.get(apiPath("/agentcc/account-pools/"));
      setAccounts(Array.isArray(data?.accounts) ? data.accounts : []);
      setOAuthProviders(
        Array.isArray(data?.oauth_providers) ? data.oauth_providers : [],
      );
      setCodexSubscriptionEnabled(data?.codex_subscription_enabled === true);
      setCodexOAuthConfigured(data?.codex_oauth_configured === true);
      setOauthClientConfigs(
        Array.isArray(data?.oauth_client_configs)
          ? data.oauth_client_configs
          : [],
      );
    } catch (err) {
      setError(extractPoolError(err, "Failed to load connected accounts."));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAccounts();
  }, [fetchAccounts]);

  const startOAuth = useCallback(
    async ({ provider, label, scope = "personal", redirectUri }) => {
      const normalized = normalizeOAuthProviderId(provider);
      const payload = {
        provider,
        label,
        scope,
      };
      if (redirectUri) {
        payload.redirect_uri = redirectUri;
      } else if (normalized !== "openai-codex") {
        payload.redirect_uri = `${window.location.origin}/dashboard/gateway/accounts`;
      }
      const { data } = await axios.post(
        apiPath("/agentcc/account-pools/oauth/start/"),
        payload,
        { withCredentials: true },
      );
      return data;
    },
    [],
  );

  const exchangeOAuth = useCallback(
    async ({
      code,
      state,
      provider,
      label,
      scope = "personal",
      redirectUri,
    }) => {
      const payload = {
        code,
        state,
        ...(provider ? { provider } : {}),
        ...(label ? { label } : {}),
        ...(scope ? { scope } : {}),
        ...(redirectUri ? { redirect_uri: redirectUri } : {}),
      };
      const { data } = await axios.post(
        apiPath("/agentcc/account-pools/oauth/exchange/"),
        payload,
      );
      await fetchAccounts();
      return data;
    },
    [fetchAccounts],
  );

  const togglePaused = useCallback(
    async (accountId, paused) => {
      await axios.patch(
        apiPath("/agentcc/account-pools/{account_id}/", {
          account_id: accountId,
        }),
        { paused },
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const refreshOAuth = useCallback(
    async (accountId) => {
      await axios.post(
        apiPath("/agentcc/account-pools/{account_id}/oauth/refresh/", {
          account_id: accountId,
        }),
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const updateAccount = useCallback(
    async (accountId, patch) => {
      await axios.patch(
        apiPath("/agentcc/account-pools/{account_id}/", {
          account_id: accountId,
        }),
        patch,
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const saveOAuthClient = useCallback(async (config) => {
    const { data } = await axios.put(
      apiPath("/agentcc/account-pools/oauth/client-config/"),
      config,
    );
    const savedProvider = normalizeOAuthProviderId(
      data?.provider || config?.provider,
    );
    const savedClientId = String(
      data?.client_id || config?.client_id || "",
    ).trim();
    if (savedProvider && savedClientId) {
      setOauthClientConfigs((prev) => {
        const rest = prev.filter(
          (item) => normalizeOAuthProviderId(item?.provider) !== savedProvider,
        );
        return [
          ...rest,
          {
            provider: savedProvider,
            client_id: savedClientId,
            configured: true,
            has_secret: Boolean(config?.client_secret),
          },
        ];
      });
    }
    return data;
  }, []);

  const removeAccount = useCallback(
    async (accountId) => {
      await axios.delete(
        apiPath("/agentcc/account-pools/{account_id}/", {
          account_id: accountId,
        }),
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  return {
    accounts,
    oauthProviders,
    codexSubscriptionEnabled,
    codexOAuthConfigured,
    oauthClientConfigs,
    loading,
    error,
    refetch: fetchAccounts,
    startOAuth,
    exchangeOAuth,
    togglePaused,
    updateAccount,
    saveOAuthClient,
    refreshOAuth,
    removeAccount,
  };
}
