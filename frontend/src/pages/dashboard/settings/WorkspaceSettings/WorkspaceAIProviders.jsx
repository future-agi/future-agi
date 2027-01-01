import React, { useState } from "react";
import { Helmet } from "react-helmet-async";
import { useLocation, useParams } from "react-router-dom";
import { LoadingButton } from "@mui/lab";
import { Stack, Typography } from "@mui/material";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import AIProviders from "src/pages/dashboard/settings/AIProviders";

// AI Providers reads and changes the keys and models of the current workspace.
// The page of another workspace asks to switch to it first, so nothing is shown
// from, saved in or deleted from the wrong one.
export default function WorkspaceAIProviders() {
  const { workspaceId } = useParams();
  const { pathname } = useLocation();
  const { currentWorkspaceId, isReady, switchWorkspace } = useWorkspace();
  const [switching, setSwitching] = useState(false);

  const handleSwitch = () => {
    setSwitching(true);
    // A successful switch reloads this page; a failed one is reported by
    // switchWorkspace itself.
    switchWorkspace(workspaceId, currentWorkspaceId, {
      redirectTo: pathname,
    }).catch(() => setSwitching(false));
  };

  return (
    <>
      <Helmet>
        <title>Workspace AI Providers</title>
      </Helmet>
      {isReady && workspaceId === currentWorkspaceId && <AIProviders />}
      {isReady && workspaceId !== currentWorkspaceId && (
        <Stack spacing={2} alignItems="flex-start" sx={{ px: "2px" }}>
          <Typography variant="subtitle1">AI Providers</Typography>
          <Typography variant="body2" color="text.secondary">
            Switch to this workspace to see and change its AI providers.
          </Typography>
          <LoadingButton
            variant="contained"
            color="primary"
            size="small"
            loading={switching}
            onClick={handleSwitch}
          >
            Switch to this workspace
          </LoadingButton>
        </Stack>
      )}
    </>
  );
}
