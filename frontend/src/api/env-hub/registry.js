import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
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

const entryActionPath = (handle, name, action) =>
  `/simulate/api/hub/environments/${encodeURIComponent(normalizeHandle(handle))}/${encodeURIComponent(name)}/${action}/`;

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
    await axios.post(entryActionPath(handle, name, "fork"), payload, {
      headers: {
        "Idempotency-Key": idempotencyKey || harnessIdempotencyKey(),
      },
    })
  ).data;
};

export const pullEnvHubEntry = async ({ handle, name, version }) => {
  const payload = version ? { version } : {};
  return (await axios.post(entryActionPath(handle, name, "pull"), payload))
    .data;
};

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
  return (await axios.post(entryActionPath(handle, name, "moderate"), payload))
    .data;
};

export const claimEnvHubPublisher = async ({
  handle,
  displayName,
  kind = ENV_HUB_PUBLISHER_KIND.ORGANIZATION,
}) =>
  (
    await axios.post("/simulate/api/hub/publishers/", {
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
