import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { Helmet } from "react-helmet-async";

import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { EMBED_STATUS, EmbeddedSurface } from "src/sections/omega/embed";
import { useConsolePaletteBridge } from "src/sections/common/CommandPalette/consoleBridge";
import {
  badgeText,
  readConsoleInbox,
  reportConsoleInbox,
  useConsoleInbox,
} from "src/sections/omega/shell/console-inbox";
import { maybeNotifyInbox } from "src/sections/omega/shell/console-notify";

import { useConsoleChrome } from "./console-chrome-link";
import {
  CONSOLE_BASE_PATH,
  CONSOLE_NO_KEY_TIMEOUT_MS,
  CONSOLE_ROUTE_MODE,
  consoleAddress,
  consoleFrameAttributes,
  consoleOrigin,
} from "./console-config";
import { CONSOLE_LABEL, consoleGateCopy } from "./console-copy";
import ConsoleViewerPanel from "./ConsoleViewerPanel";
import { createConsoleTelemetry } from "./console-telemetry";
import { MINT_STATE, createAssertionMinter } from "./session-assertion";
import { useConsoleKey } from "./use-console-key";
import { useHostNavigateMessages } from "./use-host-navigate";
import { useHostWorkspaceMessages } from "./use-host-workspaces";

// The Omega Console in a full-width frame. The frame gets fresh Omega session
// assertions as its keys over omega-embed/1 (as many as each hello asks for,
// CP P7), follows the Future AGI theme, and keeps its route in step with this
// page's URL both ways. Its health reports go to Future AGI's error tracker
// (P8) and its Inbox count to the product switcher and this tab's title
// (P15). The Console draws its own sidebar; its "Future AGI" entry brings the
// user back here. The frame counts as connected only once the Console's gate
// confirms the key it was handed (embed.gate "ready"), and only for the
// document that is in the frame now: the Console names its document in every
// hello and gate, so a Console page that reloads in place goes back
// to opening until its new document confirms its own key.

// Who reads the routing detail when the Console doesn't answer: an
// organization owner or admin, or a workspace admin. It comes from the
// organization and workspace contexts the page's access check already reads
// (shell/omega-access.js), never a new request: the backend's levels
// (8 = admin, 15 = owner), or, when a level is missing, the role names the
// settings nav checks (ROLES.OWNER, ADMIN and WORKSPACE_ADMIN in
// src/utils/rolePermissionMapping.js, written out here because many tests
// replace that module). Anyone else, and anyone whose role hasn't loaded,
// gets the line that asks their admin.
const ADMIN_LEVEL = 8;
const isAdminLevel = (value) =>
  value !== null &&
  value !== undefined &&
  value !== "" &&
  Number(value) >= ADMIN_LEVEL;
const ADMIN_ROLES = new Set(["Owner", "Admin", "workspace_admin"]);

const fallbackMinter = createAssertionMinter();

export default function ConsoleFrame({
  src,
  mintAssertion,
  onViewerRefused,
  onNoWorkspaceRefused,
}) {
  const expectedOrigin = useMemo(() => consoleOrigin(src), [src]);
  const frame = useMemo(() => consoleFrameAttributes(src), [src]);
  const containerRef = useRef(null);
  const [status, setStatus] = useState(EMBED_STATUS.connecting);
  const [notConfigured, setNotConfigured] = useState(false);
  const [probeAttempt, setProbeAttempt] = useState(0);
  const key = useConsoleKey(mintAssertion ? { mintAssertion } : undefined);
  const { setFrameShown } = useConsoleChrome();
  const telemetry = useMemo(() => createConsoleTelemetry(), []);
  const inbox = useConsoleInbox();
  const { orgLevel, currentOrganizationRole } = useOrganization();
  const { wsLevel, currentWorkspaceRole } = useWorkspace();
  const admin =
    isAdminLevel(orgLevel) ||
    isAdminLevel(wsLevel) ||
    ADMIN_ROLES.has(currentOrganizationRole) ||
    ADMIN_ROLES.has(currentWorkspaceRole);

  const connected = status === EMBED_STATUS.connected;
  const copy = useMemo(() => {
    // The no-answer panel names, for an admin, where this frame looked for
    // the Console.
    const words = consoleGateCopy(key.mintFailure, { src, admin });
    // Waiting for the Console to confirm its key is still part of opening it,
    // so the pending panel keeps the same words.
    return { ...words, checking: words.connecting };
  }, [key.mintFailure, src, admin]);

  const { onStatusChange: keyStatusChange } = key;
  const onStatusChange = useCallback(
    (next) => {
      setStatus(next);
      keyStatusChange(next);
    },
    [keyStatusChange],
  );

  const onBadge = useCallback((count) => {
    const previous = readConsoleInbox();
    reportConsoleInbox(count);
    maybeNotifyInbox(previous, count);
  }, []);

  useHostNavigateMessages({ containerRef, expectedOrigin, enabled: connected });
  // The Console's workspace switcher: this page lists the workspaces and
  // performs the switch (use-host-workspaces.js).
  useHostWorkspaceMessages({
    containerRef,
    expectedOrigin,
    enabled: connected,
  });
  // The bridge the Console uses to open the app palette (mounted once for the
  // whole route by its layout) and to hand it its commands.
  useConsolePaletteBridge({ containerRef, expectedOrigin, enabled: connected });

  useEffect(() => {
    setFrameShown(connected);
  }, [connected, setFrameShown]);
  useEffect(() => () => setFrameShown(false), [setFrameShown]);

  // The exchange refused a viewer or a member without a workspace seat:
  // swap out the frame so the iframe never sits on a generic "Future AGI is unavailable" error.
  const viewerRefused = key.mintFailure === MINT_STATE.VIEWER;
  const noWorkspaceRefused = key.mintFailure === MINT_STATE.NO_WORKSPACE;
  const [workspaceRetried, setWorkspaceRetried] = useState(false);
  useEffect(() => {
    if (viewerRefused) onViewerRefused?.();
  }, [viewerRefused, onViewerRefused]);
  useEffect(() => {
    if (noWorkspaceRefused) {
      setWorkspaceRetried(false);
      onNoWorkspaceRefused?.();
    }
  }, [noWorkspaceRefused, onNoWorkspaceRefused]);
  const checkWorkspaceAccess = useCallback(
    () => (mintAssertion || fallbackMinter)({ count: 1 }),
    [mintAssertion],
  );

  // When the Console points at a same-origin path (default /omega/console/),
  // probe it so an unconfigured deployment that returns 404 degrades
  // immediately to an honest configuration panel instead of hanging on a 404 iframe.
  useEffect(() => {
    if (frame.crossOrigin || typeof fetch !== "function") {
      setNotConfigured(false);
      return undefined;
    }
    const controller =
      typeof AbortController !== "undefined" ? new AbortController() : null;
    let cancelled = false;
    const { address } = consoleAddress(src);
    fetch(address, {
      method: "HEAD",
      cache: "no-store",
      credentials: "same-origin",
      signal: controller?.signal,
    })
      .then((res) => {
        if (cancelled) return;
        if (res && (res.status === 404 || res.status === 410)) {
          setNotConfigured(true);
        } else {
          setNotConfigured(false);
        }
      })
      .catch(() => {
        // Network or aborted probe: let EmbeddedSurface's own handshake/diagnosis handle it.
      });
    return () => {
      cancelled = true;
      controller?.abort();
    };
  }, [src, frame.crossOrigin, probeAttempt]);

  const title =
    inbox > 0 ? `(${badgeText(inbox)}) ${CONSOLE_LABEL}` : CONSOLE_LABEL;

  if (noWorkspaceRefused && !workspaceRetried) {
    return (
      <Box
        data-testid="omega-tab-console"
        data-state="no-workspace"
        sx={{ flex: "1 1 auto", display: "flex", minHeight: 0 }}
      >
        <Helmet>
          <title>{title}</title>
        </Helmet>
        <ConsoleViewerPanel
          variant="no-workspace"
          checkAccess={checkWorkspaceAccess}
          onAllowed={() => setWorkspaceRetried(true)}
        />
      </Box>
    );
  }

  if (notConfigured) {
    const { address } = consoleAddress(src);
    return (
      <Box
        data-testid="omega-tab-console"
        data-state="not-configured"
        sx={{
          flex: "1 1 auto",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          px: 2,
          bgcolor: "background.default",
        }}
      >
        <Helmet>
          <title>{title}</title>
        </Helmet>
        <Stack
          spacing={2}
          alignItems="center"
          sx={{ maxWidth: 460, textAlign: "center" }}
        >
          <Typography
            variant="m3"
            fontWeight="fontWeightSemiBold"
            color="text.primary"
          >
            Omega Console is not configured on this deployment
          </Typography>
          <Typography variant="s1" color="text.secondary">
            {admin
              ? `No Omega Console service answered at ${address}. Follow "Omega gateway and Console (optional)" in INSTALLATION.md (and deploy/README.md#omega-console) to configure the Omega Console bundle or set VITE_OMEGA_CONSOLE_URL, then try again.`
              : "Ask your workspace admin to configure Omega Console for this deployment."}
          </Typography>
          <Button
            variant="contained"
            color="inherit"
            size="small"
            sx={(theme) => ({
              bgcolor: "background.inverse",
              color: "background.paper",
              "&:hover": {
                bgcolor:
                  theme.palette.mode === "light"
                    ? theme.palette.grey[800]
                    : theme.palette.grey[200],
              },
            })}
            onClick={() => {
              setNotConfigured(false);
              setProbeAttempt((n) => n + 1);
            }}
          >
            Try again
          </Button>
        </Stack>
      </Box>
    );
  }

  return (
    <Box
      ref={containerRef}
      // The shell's route tests find every tab entry by data-testid
      // "omega-tab-<tab>".
      data-testid="omega-tab-console"
      data-state={status}
      data-frame-origin={frame.crossOrigin ? "console" : "same"}
      sx={{
        flex: "1 1 auto",
        display: "flex",
        flexDirection: "column",
        width: 1,
        height: 1,
        minWidth: 0,
        minHeight: 0,
      }}
    >
      <Helmet>
        <title>{title}</title>
      </Helmet>
      <EmbeddedSurface
        src={src}
        expectedOrigin={expectedOrigin || undefined}
        getToken={key.getToken}
        getTokens={key.getTokens}
        basePath={CONSOLE_BASE_PATH}
        routeMode={CONSOLE_ROUTE_MODE}
        title={CONSOLE_LABEL}
        label={CONSOLE_LABEL}
        copy={copy}
        // The Console signs in through Future AGI only, so the gate offers no
        // "open it directly" link (an empty string turns it off).
        openHref=""
        noKeyTimeoutMs={CONSOLE_NO_KEY_TIMEOUT_MS}
        // Handing the key over proves nothing: the Console may turn it down
        // or never answer. It is connected only once its gate says "ready";
        // until then the panel stays pending, then shows why it is not.
        requireGate
        // The Console names its document (doc) in every hello and gate and
        // uses only a key that echoes it: one without a doc is not the
        // Console, and an in-place reload is a new document to confirm.
        requireDoc
        onStatusChange={onStatusChange}
        onTelemetry={telemetry.report}
        onBadge={onBadge}
        allow={frame.allow}
        sandbox={frame.sandbox}
      />
    </Box>
  );
}

ConsoleFrame.propTypes = {
  src: PropTypes.string.isRequired,
  mintAssertion: PropTypes.func,
  onViewerRefused: PropTypes.func,
  onNoWorkspaceRefused: PropTypes.func,
};
