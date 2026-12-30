import React, { useState, useEffect, useCallback } from "react";
import { Alert, alpha, Box, Button, Typography } from "@mui/material";
import { useLocation, useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { useAuthContext } from "src/auth/hooks";
import Iconify from "src/components/iconify";

// ----------------------------------------------------------------------

const SESSION_STORAGE_KEY = "2fa-banner-dismissed";
const ENFORCEMENT_BLOCK_EVENT = "2fa-enforcement-block";

// ----------------------------------------------------------------------

export default function TwoFactorBanner() {
  const navigate = useNavigate();
  const location = useLocation();
  const { logout, user } = useAuthContext();

  const [graceEnds, setGraceEnds] = useState(null);
  const [blocked, setBlocked] = useState(false);
  const [dismissed, setDismissed] = useState(false);

  const has2faEnabled = Boolean(user?.has_2fa_enabled ?? user?.has2faEnabled);
  const org2faRequired = Boolean(
    user?.org_2fa_required ?? user?.org2faRequired,
  );
  const org2faGraceEndsAt =
    user?.org_2fa_grace_ends_at ?? user?.org2faGraceEndsAt ?? null;
  const isOn2faSetupRoute = location.pathname.startsWith(
    paths.dashboard.settings.root,
  );

  // Restore dismissed state from sessionStorage on mount
  useEffect(() => {
    if (sessionStorage.getItem(SESSION_STORAGE_KEY) === "true") {
      setDismissed(true);
    }
  }, []);

  // Sync user-info for org 2FA requirement (grace period or expired block).
  // Depend on primitive fields so unrelated user object identity changes do
  // not clear a 403 enforcement-block event.
  useEffect(() => {
    if (!org2faRequired || has2faEnabled) {
      setGraceEnds(null);
      setBlocked(false);
    } else if (org2faGraceEndsAt) {
      const graceEnd = new Date(org2faGraceEndsAt);
      if (graceEnd > new Date()) {
        setGraceEnds(graceEnd);
        setBlocked(false);
      } else {
        // Grace period has expired — block access immediately.
        setGraceEnds(null);
        setBlocked(true);
      }
    } else {
      // Org requires 2FA with no active grace period.
      setGraceEnds(null);
      setBlocked(true);
    }
  }, [org2faRequired, org2faGraceEndsAt, has2faEnabled]);

  // Listen for 403 enforcement-block events dispatched by the axios interceptor.
  useEffect(() => {
    const handler = () => {
      if (!has2faEnabled) {
        setBlocked(true);
      }
    };

    window.addEventListener(ENFORCEMENT_BLOCK_EVENT, handler);
    return () => window.removeEventListener(ENFORCEMENT_BLOCK_EVENT, handler);
  }, [has2faEnabled]);

  // ------------------------------------------------------------------
  // Handlers
  // ------------------------------------------------------------------

  const handleDismiss = useCallback(() => {
    setDismissed(true);
    sessionStorage.setItem(SESSION_STORAGE_KEY, "true");
  }, []);

  const handleNavigateToSecurity = useCallback(() => {
    navigate(paths.dashboard.settings.root);
  }, [navigate]);

  const handleLogout = useCallback(() => {
    logout();
  }, [logout]);

  // ------------------------------------------------------------------
  // Derived values
  // ------------------------------------------------------------------

  const daysRemaining = graceEnds
    ? Math.max(0, Math.ceil((graceEnds - new Date()) / (1000 * 60 * 60 * 24)))
    : null;

  // ------------------------------------------------------------------
  // Access restricted — blocking overlay (or inline banner on 2FA setup page)
  // ------------------------------------------------------------------

  if (blocked && !has2faEnabled) {
    if (isOn2faSetupRoute) {
      return (
        <Alert severity="error" sx={{ flexShrink: 0 }}>
          <Typography variant="body2">
            Your organization requires two-factor authentication. Set up an
            authenticator app or passkey below to restore full access.
          </Typography>
        </Alert>
      );
    }

    return (
      <Box
        sx={{
          position: "fixed",
          top: 0,
          left: 0,
          right: 0,
          bottom: 0,
          bgcolor: (theme) => alpha(theme.palette.common.black, 0.7),
          zIndex: 9999,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Box
          sx={{
            bgcolor: "background.paper",
            borderRadius: "12px",
            p: 4,
            maxWidth: 480,
            textAlign: "center",
          }}
        >
          <Iconify
            icon="solar:shield-warning-bold"
            sx={{ width: 64, height: 64, color: "warning.main", mb: 2 }}
          />

          <Typography variant="h5" gutterBottom>
            Two-factor authentication required
          </Typography>

          <Typography color="text.secondary" sx={{ mb: 3 }}>
            Your organization requires all members to enable two-factor
            authentication. Please set up 2FA to continue accessing your
            organization.
          </Typography>

          <Button
            variant="contained"
            fullWidth
            onClick={handleNavigateToSecurity}
            sx={{ mb: 1 }}
          >
            Set up 2FA
          </Button>

          <Button
            variant="text"
            color="inherit"
            fullWidth
            onClick={handleLogout}
          >
            Log out
          </Button>
        </Box>
      </Box>
    );
  }

  // ------------------------------------------------------------------
  // Grace period banner — dismissible warning
  // ------------------------------------------------------------------

  if (graceEnds && !dismissed && !has2faEnabled) {
    return (
      <Alert
        severity="warning"
        onClose={handleDismiss}
        sx={{
          flexShrink: 0,
          "& .MuiAlert-message": {
            width: "100%",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            // On a phone the button takes its own line under the words.
            flexWrap: "wrap",
            columnGap: 2,
            rowGap: 1,
          },
        }}
      >
        <Typography variant="body2" sx={{ flex: "1 1 240px" }}>
          Your organization requires two-factor authentication. You have{" "}
          <strong>
            {daysRemaining} day{daysRemaining !== 1 ? "s" : ""}
          </strong>{" "}
          to enable 2FA before your access is restricted.
        </Typography>

        <Button
          size="small"
          variant="outlined"
          color="warning"
          onClick={() => navigate(paths.dashboard.settings.root)}
          sx={{ whiteSpace: "nowrap" }}
        >
          Set up 2FA now
        </Button>
      </Alert>
    );
  }

  // ------------------------------------------------------------------
  // Nothing to show
  // ------------------------------------------------------------------

  return null;
}
