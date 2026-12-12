import React from "react";
import { Navigate, Link, useLocation } from "react-router-dom";
import { Button } from "@mui/material";
import { useObserveProjectList } from "src/api/errorFeed/error-feed";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import { LoadingScreen } from "src/components/loading-screen";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { paths } from "src/routes/paths";
import { readRememberedProject } from "./topicsContext";

export default function TopicsLanding() {
  const projects = useObserveProjectList();
  const { currentWorkspaceId } = useWorkspace();
  const { search } = useLocation();
  if (projects.isLoading) return <LoadingScreen />;
  if (projects.isError)
    return (
      <ErrorState title="Could not load projects" onRetry={projects.refetch} />
    );
  const items = projects.data ?? [];
  const remembered = readRememberedProject(currentWorkspaceId);
  const selected = items.find((p) => p.value === remembered) ?? items[0];
  if (!selected)
    return (
      <EmptyState
        variant="no-results"
        title="No projects yet"
        action={
          <Button component={Link} to={paths.dashboard.observe}>
            Open Tracing
          </Button>
        }
      />
    );
  return (
    <Navigate
      replace
      to={{ pathname: paths.dashboard.topics.overview(selected.value), search }}
    />
  );
}
