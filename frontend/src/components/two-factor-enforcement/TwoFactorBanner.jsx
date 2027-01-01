import React, { useState, useEffect, useCallback, useRef } from "react";
import { Alert, alpha, Box, Button, Typography } from "@mui/material";
import { useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { paths } from "src/routes/paths";
import { useAuthContext } from "src/auth/hooks";
import Iconify from "src/components/iconify";

// ----------------------------------------------------------------------

const SESSION_STORAGE_KEY = "2fa-banner-dismissed";
// Dispatched by the axios interceptor for every 403 `2fa_required`.
const ENFORCEMENT_BLOCK_EVENT = "2fa-enforcement-block";
// A refused page sends many events at once; one read of the user serves them.
const USER_READ_INTERVAL_MS = 30 * 1000;

// ----------------------------------------------------------------------

export default function TwoFactorBanner() {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const queryClient = useQueryClient();
  const { logout, user, refreshUser } = useAuthContext();
  const has2fa = Boolean(user?.has_2fa_enabled ?? user?.has2faEnabled);

  const [graceEnds, setGraceEnds] = useState(null);
  const [blocked, setBlocked] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const lastUserRead = useRef(0);
  const had2fa = useRef(has2fa);

  const org2faRequired = Boolean(
    user?.org_2fa_required ?? user?.org2faRequired,
  );
  const org2faGraceEndsAt =
    user?.org_2fa_grace_ends_at ?? user?.org2faGraceEndsAt ?? null;
  const isOn2faSetupRoute = pathname.startsWith(paths.dashboard.settings.root);

  // Restore dismissed state from sessionStorage on mount
  useEffect(() => {
    if (sessionStorage.getItem(SESSION_STORAGE_KEY) === "true") {
      setDismissed(true);
    }
  }, []);

  // What was refused is read again. Never a page reload: the recovery codes
  // may be on screen.
  const endBlock = useCallback(() => {
    setBlocked(false);
    queryClient.invalidateQueries();
  }, [queryClient]);

  // The policy, its grace period and the second factor can all change outside
  // this tab, so after a refusal the server says what holds now.
  const readUser = useCallback(() => {
    lastUserRead.current = Date.now();
    refreshUser?.()
      ?.then((fresh) => {
        // Sent only while a second factor is both required and missing.
        if (fresh && !fresh.org_2fa_required) endBlock();
      })
      .catch(() => {});
  }, [refreshUser, endBlock]);

  const block = useCallback(() => {
    setBlocked(true);
    if (Date.now() - lastUserRead.current < USER_READ_INTERVAL_MS) return;
    readUser();
  }, [readUser]);

  // Sync user-info for org 2FA requirement (grace period or expired block).
  // Depend on primitive fields so unrelated user object identity changes do
  // not clear a 403 enforcement-block event.
  useEffect(() => {
    if (!org2faRequired || has2fa) {
      setGraceEnds(null);
      setBlocked(false);
      return;
    }
    const graceEnd = org2faGraceEndsAt ? new Date(org2faGraceEndsAt) : null;
    if (graceEnd && graceEnd > new Date()) {
      setGraceEnds(graceEnd);
      setBlocked(false);
      return;
    }
    // No grace period, or it is over: block at once, before any refusal. The
    // user in this tab keeps the fields of a policy turned off since, so the
    // server is asked here too.
    setGraceEnds(null);
    block();
  }, [org2faRequired, org2faGraceEndsAt, has2fa, block]);

  // 403 enforcement-block events dispatched by the axios interceptor.
  useEffect(() => {
    window.addEventListener(ENFORCEMENT_BLOCK_EVENT, block);
    return () => window.removeEventListener(ENFORCEMENT_BLOCK_EVENT, block);
  }, [block]);

  // A second factor set up in this tab ends the block at once. Only a new one:
  // a factor removed elsewhere still counts here until the user is read again,
  // and ending the block for it would refetch and be refused without end.
  useEffect(() => {
    const gained = has2fa && !had2fa.current;
    had2fa.current = has2fa;
    if (gained && blocked) endBlock();
  }, [blocked, has2fa, endBlock]);

  // ------------------------------------------------------------------
  // Handlers
  // ------------------------------------------------------------------

  const handleDismiss = useCallback(() => {
    setDismissed(true);
    sessionStorage.setItem(SESSION_STORAGE_KEY, "true");
  }, []);

  const handleNavigateToSecurity = useCallback(() => {
    navigate(paths.dashboard.settings.root);
    // The block may have ended meanwhile, by a factor set up on another device
    // or by the policy being turned off; no refusal would tell this page.
    readUser();
  }, [navigate, readUser]);

  const handleLogout = useCallback(() => {
    logout();
  }, [logout]);

  // ------------------------------------------------------------------
  // Derived values
  // ------------------------------------------------------------------

  const daysRemaining = graceEnds
    ? Math.max(0, Math.ceil((graceEnds - new Date()) / (1000 * 60 * 60 * 24)))
    : null;
  // Inside the grace period only a few actions, such as showing a machine
  // key, are refused; those say why themselves.
  const inGrace = Boolean(graceEnds && graceEnds > new Date());
  const restricted = blocked && !has2fa && !inGrace;

  // ------------------------------------------------------------------
  // Access restricted, on the page where the second factor is set up: every
  // other request there is refused too, so an overlay would cover the setup.
  // ------------------------------------------------------------------

  if (restricted && isOn2faSetupRoute) {
    return (
      <Alert
        severity="warning"
        data-testid="two-factor-setup-required"
        sx={{ flexShrink: 0 }}
      >
        Your organization requires two-factor authentication. Set up an
        authenticator app or a passkey below to get your access back.
      </Alert>
    );
  }

  // ------------------------------------------------------------------
  // Access restricted — blocking overlay on every other page
  // ------------------------------------------------------------------

  if (restricted) {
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

  if (graceEnds && !dismissed && !has2fa) {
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
