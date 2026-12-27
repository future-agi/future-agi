import {
  useQuery,
  useMutation,
  useQueryClient,
  keepPreviousData,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

import { rotateApiKey } from "../rotate";

const QUERY_KEY = "agentcc-api-keys";

export function normalizeApiKey(key) {
  if (!key) return key;

  const expiresAt = key.expiresAt ?? key.expires_at ?? null;
  const expiresMs = expiresAt ? Date.parse(expiresAt) : Number.NaN;
  const status =
    key.status === "active" &&
    !Number.isNaN(expiresMs) &&
    expiresMs <= Date.now()
      ? "expired"
      : key.status;

  return {
    ...key,
    status,
    metadataEnforcement:
      key.metadataEnforcement ?? key.metadata_enforcement ?? "off",
    gatewayKeyId: key.gatewayKeyId ?? key.gateway_key_id ?? "",
    keyPrefix: key.keyPrefix ?? key.key_prefix ?? "",
    allowedModels: key.allowedModels ?? key.allowed_models ?? [],
    allowedProviders: key.allowedProviders ?? key.allowed_providers ?? [],
    // null when the reply does not carry it: unknown, not "any address".
    allowedIps: key.allowedIps ?? key.allowed_ips ?? null,
    createdAt: key.createdAt ?? key.created_at ?? null,
    updatedAt: key.updatedAt ?? key.updated_at ?? null,
    lastUsedAt: key.lastUsedAt ?? key.last_used_at ?? null,
    expiresAt,
    // Secret rotation (TH-14033): the API key serializers send these in
    // snake_case, like the fields above.
    previousKeyPrefix: key.previousKeyPrefix ?? key.previous_key_prefix ?? "",
    previousKeyExpiresAt:
      key.previousKeyExpiresAt ?? key.previous_key_expires_at ?? null,
    previousSecretActive:
      key.previousSecretActive ?? key.previous_secret_active ?? false,
    secretRotatedAt: key.secretRotatedAt ?? key.secret_rotated_at ?? null,
    previousSecretLastUsedAt:
      key.previousSecretLastUsedAt ?? key.previous_secret_last_used_at ?? null,
    // null when the count is unknown (request log storage is off), never 0.
    previousSecretRequestCount:
      key.previousSecretRequestCount ??
      key.previous_secret_request_count ??
      null,
  };
}

function extractApiKeyList(result) {
  if (Array.isArray(result)) return result;
  if (Array.isArray(result?.keys)) return result.keys;
  if (Array.isArray(result?.results)) return result.results;
  if (Array.isArray(result?.items)) return result.items;
  if (Array.isArray(result?.table)) return result.table;
  return [];
}

// `options` as for useQuery; the keys page passes { meta: { errorHandled:
// true } } because it shows its own error state.
export function useApiKeys(gatewayId, options = {}) {
  const params = {};
  if (gatewayId) params.gateway_id = gatewayId;

  return useQuery({
    queryKey: [QUERY_KEY, gatewayId],
    queryFn: async () => {
      const { data } = await axios.get(endpoints.gateway.apiKeys, { params });
      return extractApiKeyList(data?.result).map(normalizeApiKey);
    },
    enabled: Boolean(gatewayId),
    placeholderData: keepPreviousData,
    staleTime: 30000,
    ...options,
  });
}

export function useApiKeyDetail(keyId) {
  return useQuery({
    queryKey: [QUERY_KEY, "detail", keyId],
    queryFn: async () => {
      const { data } = await axios.get(endpoints.gateway.apiKeyDetail(keyId));
      return normalizeApiKey(data.result);
    },
    enabled: Boolean(keyId),
    staleTime: 15000,
  });
}

export function useCreateApiKey() {
  const queryClient = useQueryClient();

  // The form owns the request and its one-time reply. Don't put the secret in
  // the mutation cache, but refresh the list even if the form has since closed.
  return async (payload) => {
    const { data } = await axios.post(endpoints.gateway.createApiKey, payload);
    queryClient.invalidateQueries({ queryKey: [QUERY_KEY] });
    return normalizeApiKey(data.result);
  };
}

export function useUpdateApiKey() {
  const queryClient = useQueryClient();

  return useMutation({
    // The Edit dialog reports a failed save itself, inline: no second
    // report from the app-wide toast.
    meta: { errorHandled: true },
    mutationFn: async ({ keyId, ...payload }) => {
      const { data } = await axios.patch(
        endpoints.gateway.updateApiKey(keyId),
        payload,
      );
      return normalizeApiKey(data.result);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [QUERY_KEY] });
    },
  });
}

export function useRevokeApiKey() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async (keyId) => {
      const { data } = await axios.post(endpoints.gateway.revokeApiKey(keyId));
      return normalizeApiKey(data.result);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [QUERY_KEY] });
    },
  });
}

export function useSyncApiKeys() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async (gatewayId) => {
      const { data } = await axios.post(endpoints.gateway.syncApiKeys, {
        gateway_id: gatewayId,
      });
      return data.result;
    },
    meta: { errorHandled: true },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [QUERY_KEY] });
    },
  });
}

// Explicit replacement command: local create, expiry and old-key revoke share
// one server transaction. The ownership marker alone never revokes a source.
// Gateway enforcement is separate and can remain pending after local commit.
export function useRotateApiKey() {
  const queryClient = useQueryClient();

  const mutation = useMutation({
    // Unmounting must not retain the show-once reply for the default cache TTL.
    gcTime: 0,
    // The page says itself why a key was not replaced: no app-wide toast too.
    meta: { errorHandled: true },
    mutationFn: async (key) => {
      if (typeof key?.id !== "string" || !key.id) {
        throw new Error("Key rotation is not permitted");
      }
      return rotateApiKey(key, {
        replaceAtomically: async (payload) => {
          const { data } = await axios.post(endpoints.gateway.createApiKey, {
            ...payload,
            rotates_key_id: key.id,
            revoke_rotated_key: true,
          });
          return normalizeApiKey(data.result);
        },
      });
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: [QUERY_KEY] });
    },
  });

  return {
    ...mutation,
    reset: () => {
      // Reset detaches the observer; explicitly remove this reply as well so
      // neither secret nor created.key waits in the cache for a GC timer.
      // Match the result object, never a global mutation key or another reveal.
      if (mutation.data) {
        const cache = queryClient.getMutationCache();
        cache.getAll().forEach((entry) => {
          if (entry.state.data === mutation.data) cache.remove(entry);
        });
      }
      mutation.reset();
    },
  };
}

// Rotate a key's secret in place (TH-14033). The reply holds the new secret
// once: the mutation keeps no cache entry for it (gcTime 0), and the dialog
// that shows it drops it when it closes.
export function useRotateApiKeySecret() {
  const queryClient = useQueryClient();

  return useMutation({
    gcTime: 0,
    meta: { errorHandled: true },
    mutationFn: async ({ keyId, gracePeriod }) => {
      const { data } = await axios.post(
        endpoints.gateway.rotateApiKeySecret(keyId),
        { grace_period: gracePeriod },
      );
      const result = data?.result || {};
      return {
        key: normalizeApiKey(result),
        secret: result.key,
        gracePeriod: result.grace_period ?? gracePeriod,
        warning: result.warning || null,
      };
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: [QUERY_KEY] });
    },
  });
}

// End a rotated key's grace period now: its previous secret stops working.
export function useEndApiKeyGracePeriod() {
  const queryClient = useQueryClient();

  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (keyId) => {
      const { data } = await axios.post(
        endpoints.gateway.endApiKeyGracePeriod(keyId),
        {},
      );
      return {
        key: normalizeApiKey(data?.result),
        warning: data?.result?.warning || null,
      };
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: [QUERY_KEY] });
    },
  });
}
