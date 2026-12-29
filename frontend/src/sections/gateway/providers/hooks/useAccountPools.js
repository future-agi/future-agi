import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { uncontractedApiPath } from "src/api/contracts/api-surface";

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

export function extractPoolError(err, fallback = "Account pool request failed") {
  return (
    err?.error?.message ||
    err?.response?.data?.error?.message ||
    err?.message ||
    fallback
  );
}

// `queryClient` lets callers outside a QueryClientProvider pass an inert
// client (react-query v5's optional second argument).
export function useAccountPools({ enabled = true, silent = false, queryClient } = {}) {
  return useQuery(
    {
      queryKey: ACCOUNT_POOLS_QUERY_KEY,
      queryFn: async () => {
        const res = await axios.get(ACCOUNT_POOLS_BASE, poolConfig(silent));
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
          `${ACCOUNT_POOLS_BASE}/models`,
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
  return axios.post(`${ACCOUNT_POOLS_BASE}/test`, body, {
    ...SILENT_POOL_REQUEST_CONFIG,
    signal,
  });
}

export function useCreatePoolAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload) => {
      const res = await axios.post(
        ACCOUNT_POOLS_BASE,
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
        `${ACCOUNT_POOLS_BASE}/${encodeURIComponent(id)}`,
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
        `${ACCOUNT_POOLS_BASE}/${encodeURIComponent(id)}`,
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
        `${ACCOUNT_POOLS_BASE}/oauth/start`,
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
        `${ACCOUNT_POOLS_BASE}/oauth/exchange`,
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
        `${ACCOUNT_POOLS_BASE}/${encodeURIComponent(id)}/oauth/refresh`,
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
        `${ACCOUNT_POOLS_BASE}/oauth/client-config`,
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
        `${ACCOUNT_POOLS_BASE}/policy`,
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
        `${ACCOUNT_POOLS_BASE}/models/refresh`,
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


export function useDeleteOAuthClientConfig() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (provider) => {
      try {
        const res = await axios.delete(uncontractedApiPath("/agentcc/account-pools/oauth/client-config/{provider}/", { provider: encodeURIComponent(provider) }), POOL_REQUEST_CONFIG);
        return res?.data ?? res;
      } catch (error) {
        const status = error?.response?.status;
        if (status === 404 || status === 405) return { supported: false };
        throw error;
      }
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY }),
  });
}

export function useRefreshPoolUsage() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId) => {
      try {
        const res = await axios.post(uncontractedApiPath("/agentcc/account-pools/{accountId}/usage/refresh/", { accountId: encodeURIComponent(accountId) }), {}, POOL_REQUEST_CONFIG);
        return res?.data ?? res;
      } catch (error) {
        const status = error?.response?.status;
        if (status === 404 || status === 501) {
          await queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY });
          return { supported: false };
        }
        throw error;
      }
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ACCOUNT_POOLS_QUERY_KEY }),
  });
}
