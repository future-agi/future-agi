export const envHubKeys = {
  all: ["env-hub"],
  submissions: () => [...envHubKeys.all, "submissions"],
  submission: (submissionId) => [...envHubKeys.submissions(), submissionId],
  registry: () => [...envHubKeys.all, "registry"],
  entry: (handle, name, version = null) => [
    ...envHubKeys.registry(),
    handle,
    name,
    version,
  ],
};
