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
import { isFindingModels } from "../accountRefresh";

export const ACCOUNT_POOLS_BASE = "/agentcc/account-pools";
// GET /account-pools/models and POST /account-pools/models/refresh are served
// by Django (agentcc/urls_account_pools.py) and the gateway
// (routes_account_pools.go). Every read of the list switches here.
export const POOL_MODELS_ROUTES_AVAILABLE = true;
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

// A row refresh asks the provider twice, and a reset is one slow provider call.
// Each waits a little longer than the server does, so that its answer arrives.
const ACCOUNT_REFRESH_CONFIG = { ...POOL_REQUEST_CONFIG, timeout: 35000 };
const LIMIT_RESET_CONSUME_CONFIG = { ...POOL_REQUEST_CONFIG, timeout: 45000 };
const FINDING_MODELS_POLL_MS = 5000;

const invalidatePoolQueries = (queryClient) =>
  Promise.all(
    [
      ACCOUNT_POOLS_QUERY_KEY,
      ACCOUNT_POOL_MODELS_QUERY_KEY,
      ACCOUNT_POOL_HEALTH_QUERY_KEY,
    ].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
  );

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
      // The first model list of a new account arrives on its own.
      refetchInterval: (query) =>
        Array.isArray(query.state.data?.accounts) &&
        query.state.data.accounts.some(isFindingModels)
          ? FINDING_MODELS_POLL_MS
          : false,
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

const BUILTIN_NO_REDIRECT_OAUTH_PROVIDERS = new Set([
  "openai-codex",
  "anthropic-oauth",
  "github-models",
  "xai-oauth",
  "kimi-oauth",
  "qwen-oauth",
]);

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
    onSuccess: (data) => {
      if (data?.pending) return;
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

/** Renews one account's sign-in if it is due, then reads its models and
 * limits. A gateway without that route still renews the sign-in, and the
 * answer is then { onlySignIn: true }. */
export function useRefreshPoolAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId) => {
      try {
        const res = await axios.post(
          apiPath("/agentcc/account-pools/{account_id}/refresh/", {
            account_id: accountId,
          }),
          {},
          ACCOUNT_REFRESH_CONFIG,
        );
        return res?.data ?? res;
      } catch (err) {
        if (!isMissingRoute(err)) throw err;
        await axios.post(
          apiPath("/agentcc/account-pools/{account_id}/oauth/refresh/", {
            account_id: accountId,
          }),
          {},
          POOL_REQUEST_CONFIG,
        );
        return { onlySignIn: true };
      }
    },
    meta: { errorHandled: true },
    onSettled: () => {
      invalidatePoolQueries(queryClient);
    },
  });
}

/** One account's limit resets as the provider reports them now. */
export function useLimitReset(accountId) {
  return useQuery({
    queryKey: [...ACCOUNT_POOLS_QUERY_KEY, accountId, "limit-reset"],
    queryFn: async () => {
      const res = await axios.get(
        apiPath("/agentcc/account-pools/{account_id}/limit-reset/", {
          account_id: accountId,
        }),
        POOL_REQUEST_CONFIG,
      );
      return res?.data ?? res;
    },
    enabled: Boolean(accountId),
    staleTime: 0,
    retry: false,
    meta: { errorHandled: true },
  });
}

/** Spends one limit reset. Sending the same redeemRequestId again asks about
 * the same attempt and never spends another. */
export function useConsumeLimitReset() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ accountId, redeemRequestId }) => {
      const res = await axios.post(
        apiPath("/agentcc/account-pools/{account_id}/limit-reset/consume/", {
          account_id: accountId,
        }),
        { redeem_request_id: redeemRequestId },
        LIMIT_RESET_CONSUME_CONFIG,
      );
      return res?.data ?? res;
    },
    retry: false,
    meta: { errorHandled: true },
    onSettled: () => {
      invalidatePoolQueries(queryClient);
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

// Whether the server can remove a saved OAuth client app. It has no DELETE
// route for client-config yet, so the dialog does not offer it.
export const OAUTH_CLIENT_DELETE_AVAILABLE = false;

const isMissingRoute = (err) =>
  [404, 405, 501, 502].includes(err?.statusCode ?? err?.response?.status);

/** Removes a provider's saved OAuth client app; { supported: false } when the
 * server has no route for it. */
export function useDeleteOAuthClientConfig() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (provider) => {
      try {
        await axios.delete(
          uncontractedApiPath(
            "/agentcc/account-pools/oauth/client-config/{provider}/",
            { provider },
          ),
          POOL_REQUEST_CONFIG,
        );
        return { supported: true };
      } catch (err) {
        if (isMissingRoute(err)) return { supported: false };
        throw err;
      }
    },
    meta: { errorHandled: true },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
    },
  });
}

/** Asks the provider for one account's limits now. A server without the route
 * still gives a fresh read of what the gateway knows. */
export function useRefreshPoolUsage() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId) => {
      try {
        const res = await axios.post(
          apiPath("/agentcc/account-pools/{account_id}/usage/refresh/", {
            account_id: accountId,
          }),
          {},
          POOL_REQUEST_CONFIG,
        );
        return res?.data ?? res;
      } catch (err) {
        if (isMissingRoute(err)) return { supported: false };
        throw err;
      }
    },
    meta: { errorHandled: true },
    onSettled: () =>
      queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY }),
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
  const [oauthClientConfigs, setOauthClientConfigs] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const fetchAccounts = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const { data } = await axios.get(apiPath("/agentcc/account-pools/"));
      setAccounts(Array.isArray(data?.accounts) ? data.accounts : []);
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
    async ({ provider, label, scope = "personal", redirectUri, clientId }) => {
      const normalized = normalizeOAuthProviderId(provider);
      const payload = {
        provider,
        label,
        scope,
      };
      if (clientId) {
        payload.client_id = clientId;
      }
      if (redirectUri) {
        payload.redirect_uri = redirectUri;
      } else if (
        clientId ||
        !BUILTIN_NO_REDIRECT_OAUTH_PROVIDERS.has(normalized)
      ) {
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
      if (!data?.pending) {
        await fetchAccounts();
      }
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
