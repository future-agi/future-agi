import React, { useState, useEffect, useCallback } from "react";
import {
  Button,
  Dialog,
  DialogContent,
  Stack,
  Typography,
} from "@mui/material";
import { useAuthContext } from "src/auth/hooks";
import { useWorkspaceContext } from "src/contexts/WorkspaceContext";
import { useOrganizationContext } from "src/contexts/OrganizationContext";
import Iconify from "src/components/iconify";
import { NO_WORKSPACE_ACCESS_EVENT } from "src/utils/axios";

// ----------------------------------------------------------------------

const DEFAULT_MESSAGE = "Ask an admin to add you to a workspace.";

// ----------------------------------------------------------------------

export default function NoWorkspaceAccessBanner() {
  const { logout } = useAuthContext();
  const { workspace } = useWorkspaceContext();
  const { organization } = useOrganizationContext();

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
  useEffect(() => {
    if (workspace?.id) {
      setBlocked(false);
    }
  }, [workspace?.id, organization?.id]);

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
    <Dialog
      open
      maxWidth="xs"
      fullWidth
      aria-labelledby="no-workspace-access-title"
      aria-describedby="no-workspace-access-description"
    >
      <DialogContent sx={{ py: 4, px: 3, textAlign: "center" }}>
        <Iconify
          icon="solar:lock-keyhole-minimalistic-linear"
          width={48}
          sx={{ color: "warning.main", mb: 2 }}
        />

        <Typography id="no-workspace-access-title" variant="h5" gutterBottom>
          Workspace access required
        </Typography>

        <Typography
          id="no-workspace-access-description"
          variant="body2"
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
      </DialogContent>
    </Dialog>
  );
}
