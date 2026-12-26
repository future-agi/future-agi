import { useState } from "react";

import { useEnvironmentBuildLogs } from "src/api/simulate-environments/sandboxLogs";

interface BuildLogsOptions {
  backed: boolean;
  building: boolean;
  // The build failed or waits for an answer: its strip reads the log while the drawer is closed.
  stopped: boolean;
}

export default function useBuildLogs(
  envId: string | undefined,
  { backed, building, stopped }: BuildLogsOptions,
) {
  const [buildLogsOpen, setBuildLogsOpen] = useState(false);
  const [buildLogsFocusLineId, setBuildLogsFocusLineId] = useState<
    string | null
  >(null);
  const buildLogsQuery = useEnvironmentBuildLogs(envId, {
    enabled: Boolean(backed && envId && (buildLogsOpen || stopped)),
    live: Boolean(building && buildLogsOpen),
  });
  const openBuildLogs = (focusLineId: string | null = null) => {
    setBuildLogsFocusLineId(focusLineId || null);
    setBuildLogsOpen(true);
  };

  return {
    buildLog: buildLogsQuery.data ?? null,
    buildLogsQuery,
    buildLogsOpen,
    buildLogsFocusLineId,
    openBuildLogs,
    closeBuildLogs: () => setBuildLogsOpen(false),
  };
}

export type BuildLogs = ReturnType<typeof useBuildLogs>;
