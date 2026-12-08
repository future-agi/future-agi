import React from "react";
import { Navigate } from "react-router-dom";
import { LoadingScreen } from "src/components/loading-screen";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { readRememberedProject } from "./hubContext";
import { HUB_TABS, hubPath } from "./insightsHubLinks";

// /dashboard/insights: the project last opened in this workspace, on its
// default tab, or the Reports "pick a project" page. In a new tab the
// workspace is known only once the signed-in user loads, so it waits for it.
export default function InsightsHubLanding() {
  const { currentWorkspaceId, isReady } = useWorkspace();
  if (!isReady) return <LoadingScreen />;
  const projectId = readRememberedProject(currentWorkspaceId);
  return (
    <Navigate
      to={projectId ? hubPath(projectId) : hubPath(null, HUB_TABS.REPORTS)}
      replace
    />
  );
}
