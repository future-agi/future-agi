import { LogsDrawer } from "src/sections/simulate/components/logs";
import type { BuildLogs } from "./useBuildLogs";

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
