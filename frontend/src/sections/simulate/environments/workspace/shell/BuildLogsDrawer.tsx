import type { ComponentProps, ComponentType } from "react";

import { LogsDrawer as LogsDrawerJs } from "src/sections/simulate/components/logs";
import type { BuildLogs } from "./useBuildLogs";

type BuildLogsQuery = BuildLogs["buildLogsQuery"];

// Its `= null` defaults read as the type `null` from here.
const LogsDrawer = LogsDrawerJs as unknown as ComponentType<
  Omit<
    ComponentProps<typeof LogsDrawerJs>,
    "error" | "emptyText" | "onDownload" | "onLoadMore" | "onRetry"
  > & {
    error: BuildLogsQuery["error"];
    emptyText: string;
    onDownload?: BuildLogsQuery["download"];
    onLoadMore?: BuildLogsQuery["loadMore"];
    onRetry: BuildLogsQuery["refetch"];
  }
>;

export default function BuildLogsDrawer({
  buildLogs,
  building,
}: {
  buildLogs: BuildLogs;
  building: boolean;
}) {
  const {
    buildLog,
    buildLogsQuery,
    buildLogsOpen,
    buildLogsFocusLineId,
    closeBuildLogs,
  } = buildLogs;
  return (
    <LogsDrawer
      open={buildLogsOpen}
      onClose={closeBuildLogs}
      log={buildLog}
      loading={buildLogsQuery.isLoading}
      error={buildLogsQuery.error}
      onRetry={buildLogsQuery.refetch}
      retrying={Boolean(buildLogsQuery.isFetching)}
      title={buildLog?.title || "Build log"}
      subtitle={
        buildLog?.live || building
          ? "Live while it builds"
          : "The last build of this environment"
      }
      focusLineId={buildLogsFocusLineId}
      emptyText="No build log recorded for this environment yet."
      onDownload={buildLog ? buildLogsQuery.download : undefined}
      onLoadMore={buildLogsQuery.hasMore ? buildLogsQuery.loadMore : undefined}
      loadingMore={Boolean(buildLogsQuery.loadingMore)}
    />
  );
}
