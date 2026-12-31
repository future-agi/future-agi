import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import { Helmet } from "react-helmet-async";

import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { EMBED_STATUS, EmbeddedSurface } from "src/sections/omega/embed";
import {
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
} from "src/sections/omega/shared";
import { useConsolePaletteBridge } from "src/sections/common/CommandPalette/consoleBridge";
import {
  badgeText,
  keepConsoleInbox,
  readConsoleInbox,
  reportConsoleInbox,
  useConsoleInbox,
} from "src/sections/omega/shell/console-inbox";
import { maybeNotifyInbox } from "src/sections/omega/shell/console-notify";

import { explainConsoleNoHello } from "./console-answer";
import { useConsoleChrome } from "./console-chrome-link";
import {
  CONSOLE_BASE_PATH,
  CONSOLE_KEY_CHECK_TIMEOUT_MS,
  CONSOLE_NO_KEY_TIMEOUT_MS,
  CONSOLE_ROUTE_MODE,
  CONSOLE_SLOW_AFTER_MS,
  consoleFrameAttributes,
  consoleOrigin,
} from "./console-config";
import {
  CONSOLE_LABEL,
  CONSOLE_SIGN_IN_EXPIRED_RELOAD_TEST_ID,
  SIGN_IN_LABEL,
  consoleExpiredSignInCopy,
  consoleGateCopy,
} from "./console-copy";
import ConsoleReauthNotice from "./ConsoleReauthNotice";
import ConsoleViewerPanel from "./ConsoleViewerPanel";
import { createConsoleTelemetry } from "./console-telemetry";
import { MINT_STATE, createAssertionMinter } from "./session-assertion";
import { useConsoleKey } from "./use-console-key";
import { useConsoleReauth } from "./use-console-reauth";
import { useConsoleSignInExpired } from "./useConsoleSignInExpired";
import { useHostNavigateMessages } from "./use-host-navigate";
import { useHostSkillsMessages } from "./use-host-skills";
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
  const { expired: signInExpired } = useConsoleSignInExpired({ status });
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
  const reloadPage = useCallback(() => {
    window.location.reload();
  }, []);
  const { onStatusChange: keyStatusChange, forgetFailure } = key;
  const needsReauth = key.mintFailure === MINT_STATE.REAUTH;
  const [opening, setOpening] = useState(0);
  const [stepUpOpen, setStepUpOpen] = useState(false);
  // An open Console asks for its next key in place and keeps what the person
  // typed. One that never opened is loaded afresh.
  const onConfirmed = useCallback(() => {
    forgetFailure();
    if (!connected) setOpening((n) => n + 1);
  }, [connected, forgetFailure]);
  const reauth = useConsoleReauth({
    needed: needsReauth,
    open: connected,
    stepUpOpen,
    mintAssertion: mintAssertion || fallbackMinter,
    onConfirmed,
  });
  const words = useMemo(() => {
    // The no-answer panel names, for an admin, where this frame looked for
    // the Console.
    const gate = consoleGateCopy(key.mintFailure, { src, admin });
    // Waiting for the Console to confirm its key is still part of opening it,
    // so the pending panel keeps the same words.
    return { ...gate, checking: gate.connecting };
  }, [key.mintFailure, src, admin]);
  // Reconnect brings no key back while the person has to act first.
  let nextStep = null;
  if (needsReauth)
    nextStep = { ...reauth.action, secondary: reauth.secondaryAction };
  else if (key.mintFailure === MINT_STATE.SIGNED_OUT)
    nextStep = { label: SIGN_IN_LABEL, onClick: reauth.signIn };
  // An expired sign-in to this site goes first, since only a reload gets past
  // it: the confirmation's words, strip and prompt wait until it's over.
  let copy = words;
  if (signInExpired) {
    copy = consoleExpiredSignInCopy({ onReload: reloadPage });
  } else if (nextStep) {
    copy = {
      ...words,
      needsKey: needsReauth ? reauth.copy : words.needsKey,
      action: (shown) =>
        shown === EMBED_STATUS.needsKey ? nextStep : undefined,
    };
  }

  const onStatusChange = useCallback(
    (next) => {
      setStatus(next);
      keyStatusChange(next);
    },
    [keyStatusChange],
  );

  const { report } = telemetry;
  const onTelemetry = useCallback(
    (message) => {
      // The Console's own step-up renews the same sign-in.
      if (message?.kind === "reauth" && message.state === "done") {
        forgetFailure();
      }
      report(message);
    },
    [report, forgetFailure],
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
  // The workspace's skills from /dashboard/skills (use-host-skills.js).
  useHostSkillsMessages({ containerRef, expectedOrigin, enabled: connected });
  // The bridge the Console uses to open the app palette (mounted once for the
  // whole route by its layout) and to hand it its commands.
  useConsolePaletteBridge({ containerRef, expectedOrigin, enabled: connected });

  useEffect(() => {
    setFrameShown(connected);
  }, [connected, setFrameShown]);
  useEffect(() => () => setFrameShown(false), [setFrameShown]);
  // The count in the tab's title holds for as long as the Console is open.
  useEffect(() => (connected ? keepConsoleInbox() : undefined), [connected]);

  // The exchange refused a viewer or a member without a workspace seat:
  // swap out the frame so the iframe never sits on a generic "Future AGI is unavailable" error.
  const viewerRefused =
    key.mintFailure === MINT_STATE.VIEWER ||
    key.mintFailure === MINT_STATE.OPERATOR
      ? key.mintFailure
      : null;
  const noWorkspaceRefused = key.mintFailure === MINT_STATE.NO_WORKSPACE;
  const [workspaceRetried, setWorkspaceRetried] = useState(false);
  useEffect(() => {
    if (viewerRefused) onViewerRefused?.(viewerRefused);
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

  // Written at once (defer={false} below): Helmet's default waits for the next
  // animation frame, and a browser draws none in a tab that is behind another
  // one, which is where this count is read.
  const title =
    inbox > 0 ? `(${badgeText(inbox)}) ${CONSOLE_LABEL}` : CONSOLE_LABEL;

  if (noWorkspaceRefused && !workspaceRetried) {
    return (
      <Box
        data-testid="omega-tab-console"
        data-state="no-workspace"
        sx={{ flex: "1 1 auto", display: "flex", minHeight: 0 }}
      >
        <Helmet defer={false}>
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
      <Helmet defer={false}>
        <title>{title}</title>
      </Helmet>
      {connected && signInExpired ? (
        <Alert
          severity="warning"
          data-testid="omega-console-sign-in-expired"
          sx={{ flexShrink: 0, minWidth: 0 }}
          action={
            <Button
              size="small"
              color="inherit"
              onClick={reloadPage}
              data-testid={CONSOLE_SIGN_IN_EXPIRED_RELOAD_TEST_ID}
              sx={{ whiteSpace: "nowrap" }}
            >
              {SIGN_IN_EXPIRED_ACTION}
            </Button>
          }
        >
          {`${SIGN_IN_EXPIRED_TITLE}. ${SIGN_IN_EXPIRED_DESCRIPTION}`}
        </Alert>
      ) : null}
      {needsReauth && connected && !signInExpired ? (
        <ConsoleReauthNotice
          text={reauth.copy.notice}
          action={reauth.action}
          secondaryAction={reauth.secondaryAction}
        />
      ) : null}
      <EmbeddedSurface
        key={opening}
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
        // A slow line or a busy server is a wait, not a broken installation:
        // the panel says so and keeps going. A frame left with an error page
        // is loaded once more, and so is one that found no Console, when the
        // Console is back.
        keyCheckTimeoutMs={CONSOLE_KEY_CHECK_TIMEOUT_MS}
        explainNoHello={explainConsoleNoHello}
        slowAfterMs={CONSOLE_SLOW_AFTER_MS}
        // Handing the key over proves nothing: the Console may turn it down
        // or never answer. It is connected only once its gate says "ready";
        // until then the panel stays pending, then shows why it is not.
        requireGate
        // The Console names its document (doc) in every hello and gate and
        // uses only a key that echoes it: one without a doc is not the
        // Console, and an in-place reload is a new document to confirm.
        requireDoc
        onStatusChange={onStatusChange}
        onTelemetry={onTelemetry}
        onBadge={onBadge}
        onStepUpOpenChange={setStepUpOpen}
        allow={frame.allow}
        sandbox={frame.sandbox}
      />
      {signInExpired ? null : reauth.dialog}
    </Box>
  );
}

ConsoleFrame.propTypes = {
  src: PropTypes.string.isRequired,
  mintAssertion: PropTypes.func,
  onViewerRefused: PropTypes.func,
  onNoWorkspaceRefused: PropTypes.func,
};
