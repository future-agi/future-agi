import React, { useState, useEffect, useCallback } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { useAuthContext } from "src/auth/hooks";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useOrganization } from "src/contexts/OrganizationContext";
import Iconify from "src/components/iconify";
import { NO_WORKSPACE_ACCESS_EVENT } from "src/utils/axios";

// ----------------------------------------------------------------------

const DEFAULT_MESSAGE = "Ask an admin to add you to a workspace.";

// ----------------------------------------------------------------------

export default function NoWorkspaceAccessBanner() {
  const { logout } = useAuthContext();
  const { workspace, currentWorkspaceId } = useWorkspace();
  const { currentOrganizationId } = useOrganization();

  const [blocked, setBlocked] = useState(false);
  const [message, setMessage] = useState(DEFAULT_MESSAGE);

  useEffect(() => {
    const handleNoWorkspaceAccess = (event) => {
      const detail = event?.detail;
      const nextMessage =
        (typeof detail?.detail === "string" && detail.detail) ||
        (typeof detail?.message === "string" && detail.message) ||
        DEFAULT_MESSAGE;
      setMessage(nextMessage);
      setBlocked(true);
    };

    window.addEventListener(
      NO_WORKSPACE_ACCESS_EVENT,
      handleNoWorkspaceAccess,
    );
    return () =>
      window.removeEventListener(
        NO_WORKSPACE_ACCESS_EVENT,
        handleNoWorkspaceAccess,
      );
  }, []);

  // Clear the blocking state if the user switches to an organization where a
  // workspace seat is available.
  const activeWorkspaceId = workspace?.id || currentWorkspaceId || null;
  useEffect(() => {
    if (activeWorkspaceId) {
      setBlocked(false);
    }
  }, [activeWorkspaceId, currentOrganizationId]);

  const handleRetry = useCallback(() => {
    window.location.reload();
  }, []);

  const handleLogout = useCallback(() => {
    logout();
  }, [logout]);

  if (!blocked) {
    return null;
  }

  return (
    <Box
      role="dialog"
      aria-modal="true"
      aria-labelledby="no-workspace-access-title"
      aria-describedby="no-workspace-access-description"
      sx={{
        position: "fixed",
        inset: 0,
        bgcolor: "action.disabledBackground",
        backdropFilter: "blur(2px)",
        zIndex: (theme) => theme.zIndex.modal,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        p: 2,
      }}
    >
      <Box
        sx={{
          bgcolor: "background.paper",
          border: 1,
          borderColor: "divider",
          borderRadius: 1.5,
          boxShadow: 24,
          p: 4,
          width: "100%",
          maxWidth: 440,
          textAlign: "center",
        }}
      >
        <Iconify
          icon="solar:lock-keyhole-minimalistic-linear"
          width={48}
          sx={{ color: "warning.main", mb: 2 }}
        />

        <Typography
          id="no-workspace-access-title"
          component="h2"
          typography="m3"
          fontWeight="fontWeightMedium"
          color="text.primary"
          sx={{ mb: 1 }}
        >
          Workspace access required
        </Typography>

        <Typography
          id="no-workspace-access-description"
          typography="s1"
          color="text.secondary"
          sx={{ mb: 3 }}
        >
          {message}
        </Typography>

        <Stack spacing={1}>
          <Button variant="contained" fullWidth onClick={handleRetry}>
            Check access again
          </Button>

          <Button
            variant="text"
            color="inherit"
            fullWidth
            onClick={handleLogout}
          >
            Log out
          </Button>
        </Stack>
      </Box>
    </Box>
  );
}
