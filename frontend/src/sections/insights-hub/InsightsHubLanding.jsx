import React from "react";
import { Navigate } from "react-router-dom";
import { LoadingScreen } from "src/components/loading-screen";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { readRememberedProject } from "./hubContext";
import { HUB_TABS, hubPath } from "./insightsHubLinks";
import { useTopicsTabFlag } from "src/sections/topics/topicsTabFlag";

// /dashboard/insights: the project last opened in this workspace, on its
// default tab, or the Topics (else Reports) "pick a project" page. In a new
// tab the workspace is known only once the signed-in user loads, so it waits.
export default function InsightsHubLanding() {
  const { currentWorkspaceId, isReady } = useWorkspace();
  const { enabled, ready } = useTopicsTabFlag();
  const pickTab = enabled ? HUB_TABS.TOPICS : HUB_TABS.REPORTS;
  if (!isReady || !ready) return <LoadingScreen />;
  const projectId = readRememberedProject(currentWorkspaceId);
  return (
    <Navigate
      to={projectId ? hubPath(projectId) : hubPath(null, pickTab)}
      replace
    />
  );
}
