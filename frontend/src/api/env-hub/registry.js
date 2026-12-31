import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import { HARNESS_CATALOGUE_KEY } from "src/api/harness/releases";
import { envHubKeys } from "./keys";

export const ENV_HUB_MODERATION_ACTION = Object.freeze({
  YANK: "yank",
  UNLIST: "unlist",
});

export const ENV_HUB_PUBLISHER_KIND = Object.freeze({
  ORGANIZATION: "organization",
});

const normalizeHandle = (handle) =>
  typeof handle === "string" && handle.startsWith("@")
    ? handle.slice(1)
    : String(handle || "");

export const forkEnvHubEntry = async ({
  handle,
  name,
  version,
  targetHandle,
  nameOverride,
  title,
  idempotencyKey,
}) => {
  const payload = {};
  if (version) payload.version = version;
  if (targetHandle) payload.handle = normalizeHandle(targetHandle);
  if (nameOverride) payload.name = nameOverride;
  if (title) payload.title = title;

  return (
    await axios.post(
      apiPath("/simulate/api/hub/environments/{handle}/{name}/fork/", {
        handle: normalizeHandle(handle),
        name,
      }),
      payload,
      {
        headers: {
          "Idempotency-Key": idempotencyKey || harnessIdempotencyKey(),
        },
      },
    )
  ).data;
};

export const pullEnvHubEntry = async ({ handle, name, version }) => {
  const payload = version ? { version } : {};
  return (
    await axios.post(
      apiPath("/simulate/api/hub/environments/{handle}/{name}/pull/", {
        handle: normalizeHandle(handle),
        name,
      }),
      payload,
    )
  ).data;
};

export const envHubUpstreamPrepareKey = (handle, name) => [
  "env-hub-prepare",
  normalizeHandle(handle),
  name,
];

export const getEnvHubUpstreamPrepareStatus = async ({
  handle,
  name,
  version,
}) => {
  const url = apiPath("/simulate/api/hub/environments/{handle}/{name}/prepare/", {
    handle: normalizeHandle(handle),
    name,
  });
  return (
    await axios.get(url, version ? { params: { version } } : undefined)
  ).data;
};

export function useEnvHubUpstreamPrepareStatus({
  handle,
  name,
  version,
  enabled = false,
  refetchInterval = false,
} = {}) {
  const normalizedHandle = normalizeHandle(handle);
  return useQuery({
    queryKey: envHubUpstreamPrepareKey(normalizedHandle, name),
    queryFn: () =>
      getEnvHubUpstreamPrepareStatus({
        handle: normalizedHandle,
        name,
        version,
      }),
    enabled: Boolean(enabled && normalizedHandle && name),
    refetchInterval,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

export const prepareEnvHubUpstreamEntry = async ({ handle, name, version }) => {
  const payload = version ? { version } : {};
  return (
    await axios.post(
      apiPath("/simulate/api/hub/environments/{handle}/{name}/prepare/", {
        handle: normalizeHandle(handle),
        name,
      }),
      payload,
    )
  ).data;
};

export function usePrepareEnvHubUpstreamEntry() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: prepareEnvHubUpstreamEntry,
    onSuccess: (response, variables) => {
      const prepareKey =
        variables?.handle && variables?.name
          ? envHubUpstreamPrepareKey(variables.handle, variables.name)
          : ["env-hub-prepare"];
      queryClient.invalidateQueries({ queryKey: HARNESS_CATALOGUE_KEY });
      queryClient.invalidateQueries({ queryKey: prepareKey });
      if (response?.status === "sealed") {
        queryClient.invalidateQueries({ queryKey: envHubKeys.registry() });
      }
    },
    meta: { errorHandled: true },
  });
}

export const moderateEnvHubEntry = async ({
  handle,
  name,
  action,
  version,
  reason,
}) => {
  const payload = { action };
  if (version) payload.version = version;
  if (reason) payload.reason = reason;
  return (
    await axios.post(
      apiPath("/simulate/api/hub/environments/{handle}/{name}/moderate/", {
        handle: normalizeHandle(handle),
        name,
      }),
      payload,
    )
  ).data;
};

export const claimEnvHubPublisher = async ({
  handle,
  displayName,
  kind = ENV_HUB_PUBLISHER_KIND.ORGANIZATION,
}) =>
  (
    await axios.post(apiPath("/simulate/api/hub/publishers/"), {
      handle: normalizeHandle(handle),
      display_name: displayName,
      kind,
    })
  ).data;

export function useForkEnvHubEntry() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: forkEnvHubEntry,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: HARNESS_CATALOGUE_KEY });
      queryClient.invalidateQueries({ queryKey: envHubKeys.registry() });
    },
    meta: { errorHandled: true },
  });
}
