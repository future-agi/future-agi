export function hasConnectedAgent({
  env,
  envState,
  backed,
  jobData,
  detailData,
}) {
  if (!backed) {
    if (env?.designBuild) return Boolean(env?.testSubject);
    return Boolean(envState?.agent);
  }
  if (jobData?.job?.metadata?.design) return false;
  if (
    Boolean(jobData?.job?.agent) ||
    Boolean(jobData?.credentials?.detected_connectors?.length)
  ) {
    return true;
  }
  return Boolean(
    detailData?.overview?.agent ||
      detailData?.settings?.agent ||
      env?.testSubject,
  );
}

export function isAgentConnectionPending({ backed, jobData, detailLoading }) {
  if (!backed || jobData?.job?.metadata?.design) return false;
  const hasJobAgent =
    Boolean(jobData?.job?.agent) ||
    Boolean(jobData?.credentials?.detected_connectors?.length);
  return !hasJobAgent && Boolean(detailLoading);
}
