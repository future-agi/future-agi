import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";

// Publishing a private environment version to the organization, and installing an exact
// published version into the current workspace.

export const publishHarnessRelease = async (releaseId) =>
  (
    await axios.post(
      apiPath("/simulate/api/harness-releases/publishing/publish/"),
      { release_id: releaseId },
    )
  ).data;

export const listHarnessReleaseVersions = async (name) =>
  (
    await axios.get(
      apiPath("/simulate/api/harness-releases/publishing/versions/"),
      { params: { name } },
    )
  ).data;

export const installHarnessReleaseVersion = async ({ name, version }) =>
  (
    await axios.post(
      apiPath("/simulate/api/harness-releases/publishing/install/"),
      { name, version },
    )
  ).data;

export const listHarnessReleaseInstalls = async (name) =>
  (
    await axios.get(
      apiPath("/simulate/api/harness-releases/publishing/installs/"),
      { params: { name } },
    )
  ).data;

const versionsKey = (name) => ["harness-release-versions", name];
const installsKey = (name) => ["harness-release-installs", name];

export const useHarnessReleaseVersions = (name) =>
  useQuery({
    queryKey: versionsKey(name),
    queryFn: () => listHarnessReleaseVersions(name),
    enabled: Boolean(name),
  });

export const useHarnessReleaseInstalls = (name) =>
  useQuery({
    queryKey: installsKey(name),
    queryFn: () => listHarnessReleaseInstalls(name),
    enabled: Boolean(name),
  });

export function usePublishHarnessRelease(name) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: publishHarnessRelease,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: versionsKey(name) });
      queryClient.invalidateQueries({ queryKey: ["harness-releases"] });
    },
    meta: { errorHandled: true },
  });
}

export function useInstallHarnessReleaseVersion(name) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: installHarnessReleaseVersion,
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: installsKey(name) }),
    meta: { errorHandled: true },
  });
}
