import { useCallback } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import {
  getSafeActionErrorMessage,
  getUpgradeRequiredMessage,
} from "src/utils/errorUtils";

import { withApiPathPrefix } from "../utils";
import { GATEWAY_CONFIG_QUERY_KEY } from "./gatewayConfigCache";

// The shared axios instance is created without a `timeout`, and axios defaults
// to 0 — wait forever. A stalled gateway request therefore never rejects, so
// React Query's isPending sticks on and the caller's UI is left disabled with
// no error (the Save button stuck on "Saving..."). Scope a timeout to the
// gateway admin calls rather than changing the global instance.
const GATEWAY_TIMEOUT = 30000;
const REQUEST_CONFIG = { timeout: GATEWAY_TIMEOUT };

// Listing a provider's models is a round trip through the gateway to a third
// party, so it gets a longer budget than a config write.
const FETCH_MODELS_CONFIG = { timeout: 60000 };

// axios surfaces a timeout as ECONNABORTED with "timeout of 30000ms exceeded",
// which is not something a user can act on.
export function asRequestError(err, action) {
  const timedOut =
    err?.code === "ECONNABORTED" ||
    /^timeout of \d+ms/.test(err?.message || "");
  if (!timedOut) return err;
  const friendly = new Error(
    `${action} timed out — the gateway did not respond. Check that it is reachable, then try again.`,
  );
  friendly.cause = err;
  return friendly;
}

// What a failed save says: the server's reason when it is safe to show (a
// 400 names the refused field in `message`), a timed-out save's own
// actionable message (see asRequestError), a missing plan or license's
// upgrade message, else `fallback`.
export function saveErrorMessage(err, fallback) {
  // The axios interceptor rejects with this typed API envelope directly.
  // Preserve the server's actionable refusal through the same length,
  // status and infrastructure-detail filters as every other validation error.
  if (err?.code === "guardrail_name_ambiguous") {
    return getSafeActionErrorMessage({ ...err, result: err.message }, fallback);
  }
  if (err?.cause) return err.message;
  return (
    getUpgradeRequiredMessage(err) || getSafeActionErrorMessage(err, fallback)
  );
}

// The config's query key lives in gatewayConfigCache.js, with the cache
// update a connector save makes (markMCPOnFromSave).
export { GATEWAY_CONFIG_QUERY_KEY } from "./gatewayConfigCache";

// Returned from every config mutation's onSuccess, so the mutation (and the
// dialog that closes on it) settles only once the config has been re-read:
// otherwise Edit, clicked straight after Save, opens on the cached config from
// before the save. The other keys are refreshed without waiting.
export function refreshGatewayConfig(queryClient, ...alsoStaleKeys) {
  alsoStaleKeys.forEach((queryKey) =>
    queryClient.invalidateQueries({ queryKey }),
  );
  return queryClient.invalidateQueries({
    queryKey: [GATEWAY_CONFIG_QUERY_KEY],
  });
}

// Whether the re-read above ended in an error. `invalidateQueries` resolves
// whether or not the refetch succeeded, so a save that landed and a re-read
// that did not would otherwise be reported as an unqualified success next to an
// unattributed error toast. Callers use it to name the half that failed.
export function gatewayConfigRefreshFailed(queryClient) {
  return queryClient
    .getQueryCache()
    .findAll({ queryKey: [GATEWAY_CONFIG_QUERY_KEY] })
    .some((query) => query.state.status === "error");
}

// A config write Django stored but could not push to the gateway: it answers
// 200 with gateway_synced:false and gateway_warning. The change is saved, so
// it is not a failure, and the gateway does not run it, so it is not a
// success either.
export class SavedButNotAppliedError extends Error {
  constructor(result) {
    const warning =
      result?.gateway_warning || "the gateway did not confirm the change.";
    super(`Saved, but the gateway did not apply it: ${warning}`);
    this.name = "SavedButNotAppliedError";
    this.savedButNotApplied = true;
    // Deliberately no `result` field: the app-wide MutationCache handler
    // (utils/queryErrorHandler) toasts errors that carry one, and this
    // warning is already shown once, by the hook.
    this.response = result;
  }
}

export function isSavedButNotApplied(error) {
  return Boolean(error?.savedButNotApplied);
}

function requireGatewayApplied(result) {
  if (result?.gateway_synced === false) {
    throw new SavedButNotAppliedError(result);
  }
  return result;
}

// A caller's onError treats the request as failed; for a change that was
// saved that would be untrue, so it is skipped for this one error. onSuccess
// (and its success toast) never runs, because the mutation rejects.
// onSettled runs as usual.
function skipCallerErrorWhenSaved(options) {
  if (!options?.onError) return options;
  return {
    ...options,
    onError: (error, ...rest) =>
      isSavedButNotApplied(error) ? undefined : options.onError(error, ...rest),
  };
}

// A gateway config write. `request` returns Django's `result`; `refresh`
// re-reads what the write changed. On gateway_synced:false the hook shows
// "Saved, but the gateway did not apply it: <gateway_warning>" as a warning,
// re-reads the config (the save did land), and rejects with
// SavedButNotAppliedError, whose message the callers' dialogs show in their
// error Alert.
//
// `errorToast` is the fallback for the one error toast this hook shows for
// any other failed save: the server's reason (saveErrorMessage), or the
// fallback when it gives none it is safe to show. The app-wide handler then
// does not toast it again, and callers show no toast of their own. A hook
// without it leaves a failed save to its callers.
export function useGatewayConfigWrite(request, refresh, mutationOptions = {}) {
  const { errorToast, ...options } = mutationOptions;
  const queryClient = useQueryClient();
  const mutation = useMutation({
    ...options,
    ...(errorToast && { meta: { ...options.meta, errorHandled: true } }),
    mutationFn: async (variables) =>
      requireGatewayApplied(await request(variables)),
    onSuccess: () => refresh(queryClient),
    onError: (error) => {
      if (isSavedButNotApplied(error)) {
        enqueueSnackbar(error.message, { variant: "warning" });
        return refresh(queryClient);
      }
      if (errorToast) {
        enqueueSnackbar(saveErrorMessage(error, errorToast), {
          variant: "error",
        });
      }
      return undefined;
    },
  });
  const { mutate: mutateOnce } = mutation;
  const mutate = useCallback(
    (variables, options) =>
      mutateOnce(variables, skipCallerErrorWhenSaved(options)),
    [mutateOnce],
  );
  return { ...mutation, mutate };
}

// `options` lets a page that reports a failed read itself (with its own
// error state) keep the app-wide error toast off it: { meta: { errorHandled:
// true } }.
export function useGatewayConfig(gatewayId, options = {}) {
  return useQuery({
    queryKey: [GATEWAY_CONFIG_QUERY_KEY, gatewayId],
    queryFn: async () => {
      const { data } = await axios.get(
        endpoints.gateway.config(gatewayId),
        REQUEST_CONFIG,
      );
      return data.result;
    },
    enabled: Boolean(gatewayId),
    staleTime: 60000,
    ...options,
  });
}

export function useProviderHealth(gatewayId) {
  return useQuery({
    queryKey: ["agentcc-provider-health", gatewayId],
    queryFn: async () => {
      const { data } = await axios.get(
        endpoints.gateway.providers(gatewayId),
        REQUEST_CONFIG,
      );
      return data.result;
    },
    enabled: Boolean(gatewayId),
    staleTime: 30000,
    refetchInterval: 60000,
  });
}

// Every write below also re-reads the stored org config (useOrgConfig): a
// guardrail save posts every section of the cached copy, so one from before
// the write would undo it. Not done in refreshGatewayConfig itself, because
// some of its callers already re-read the org config and would read it twice.
const refreshWithOrgConfig = (queryClient) =>
  refreshGatewayConfig(queryClient, ["agentcc-org-config"]);
const refreshWithProviderHealth = (queryClient) =>
  refreshGatewayConfig(
    queryClient,
    ["agentcc-org-config"],
    ["agentcc-provider-health"],
  );

async function postForResult(url, body) {
  const { data } = await axios.post(url, body, REQUEST_CONFIG);
  return data.result;
}

export function useUpdateProvider() {
  return useGatewayConfigWrite(
    async ({ gatewayId, name, config }) => {
      try {
        return await postForResult(
          endpoints.gateway.updateProvider(gatewayId),
          {
            name,
            config,
          },
        );
      } catch (err) {
        throw asRequestError(err, "Saving the provider");
      }
    },
    refreshWithProviderHealth,
    // The dialog toasts a failed save itself (a duplicate provider name, a
    // timeout...), so the app-wide handler must not toast it a second time.
    { meta: { errorHandled: true } },
  );
}

export function useRemoveProvider() {
  return useGatewayConfigWrite(
    ({ gatewayId, name }) =>
      postForResult(endpoints.gateway.removeProvider(gatewayId), { name }),
    refreshWithProviderHealth,
  );
}

export function useToggleGuardrail() {
  return useGatewayConfigWrite(
    ({ gatewayId, name, enabled }) =>
      postForResult(endpoints.gateway.toggleGuardrail(gatewayId), {
        name,
        enabled,
      }),
    refreshWithOrgConfig,
  );
}

export function useUpdateGuardrail() {
  return useGatewayConfigWrite(
    ({ gatewayId, name, config }) =>
      postForResult(endpoints.gateway.updateGuardrail(gatewayId), {
        name,
        config,
      }),
    refreshWithOrgConfig,
    { errorToast: "Could not save the guardrail. Try again." },
  );
}

export function useSetBudget() {
  return useGatewayConfigWrite(
    ({ gatewayId, level, config }) =>
      postForResult(endpoints.gateway.setBudget(gatewayId), { level, config }),
    refreshWithOrgConfig,
  );
}

export function useRemoveBudget() {
  return useGatewayConfigWrite(
    ({ gatewayId, level }) =>
      postForResult(endpoints.gateway.removeBudget(gatewayId), { level }),
    refreshWithOrgConfig,
    { errorToast: "Could not remove the budget. Try again." },
  );
}

export function useUpdateConfig() {
  return useGatewayConfigWrite(
    ({ gatewayId, config }) =>
      postForResult(endpoints.gateway.updateConfig(gatewayId), config),
    refreshWithProviderHealth,
    { errorToast: "Could not save the config. Try again." },
  );
}

// Edit one alert channel in place: `name` is its current name, `channel` its
// new name, type, url and headers. A URL or header value sent back as the
// config read shows it keeps the stored value; a rename follows into the
// rules that notify the channel (agentcc update-alert-channel).
export function useUpdateAlertChannel() {
  return useGatewayConfigWrite(
    async ({ gatewayId, name, channel }) => {
      try {
        return await postForResult(
          endpoints.gateway.updateAlertChannel(gatewayId),
          { name, channel },
        );
      } catch (err) {
        throw asRequestError(err, "Saving the channel");
      }
    },
    refreshWithProviderHealth,
    // The dialog shows a refused save itself.
    { meta: { errorHandled: true } },
  );
}

// The gateway sends one sample alert through a saved channel and answers
// { delivered, status_code, refused, error, response_body }. A destination's
// error is an answer, not a failed request; the mutation fails only when the
// platform refuses the request (an unknown or switched-off channel).
const TEST_ALERT_CHANNEL_CONFIG = { timeout: 45000 };

export function useTestAlertChannel() {
  return useMutation({
    mutationFn: async ({ gatewayId, name }) => {
      try {
        const { data } = await axios.post(
          endpoints.gateway.testAlertChannel(gatewayId),
          { name },
          TEST_ALERT_CHANNEL_CONFIG,
        );
        return data.result;
      } catch (err) {
        throw asRequestError(err, "Sending the test");
      }
    },
    meta: { errorHandled: true },
  });
}

export function useReloadConfig() {
  return useGatewayConfigWrite(
    (gatewayId) => postForResult(endpoints.gateway.reload(gatewayId), {}),
    refreshWithProviderHealth,
  );
}

export function useFetchProviderModels() {
  return useMutation({
    mutationFn: async ({
      providerName,
      baseUrl,
      apiKey,
      apiFormat,
      apiPathPrefix,
      savedModelsOnly = false,
    }) => {
      // Saved context and explicit replacement connection fields are additive.
      // Never let the provider-name branch discard a replacement key.
      const body = withApiPathPrefix(
        {
          ...(providerName ? { provider_name: providerName } : {}),
          ...(baseUrl !== undefined ? { base_url: baseUrl } : {}),
          ...(apiKey !== undefined ? { api_key: apiKey } : {}),
          ...(apiFormat !== undefined ? { api_format: apiFormat } : {}),
          ...(savedModelsOnly ? { saved_models_only: true } : {}),
        },
        apiFormat,
        apiPathPrefix,
      );
      try {
        const { data } = await axios.post(
          endpoints.gateway.providerCredentials.fetchModels,
          body,
          FETCH_MODELS_CONFIG,
        );
        return data.result;
      } catch (err) {
        throw asRequestError(err, "Loading this provider's models");
      }
    },
    // The dialog shows a failed lookup inline, under Models or the API key;
    // without this the app-wide MutationCache handler adds a second, generic
    // toast for the same error.
    meta: { errorHandled: true },
  });
}
