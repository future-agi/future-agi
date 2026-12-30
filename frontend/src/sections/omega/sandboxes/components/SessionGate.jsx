import React, { useRef } from "react";
import PropTypes from "prop-types";

import ContentSkeleton from "src/components/content-skeleton";
import {
  OMEGA_STATE,
  useOmegaSession,
  useSignInExpiredCheck,
} from "src/sections/omega/shared";
import { isReauthNeeded } from "src/sections/omega/shared/omegaStates";
import OmegaReauth from "src/sections/omega/shared/reauth/OmegaReauth";
import ReauthNotice from "src/sections/omega/shared/reauth/ReauthNotice";
import { useGateReauth } from "src/sections/omega/shared/reauth/useGateReauth";

import { useOmegaInstall } from "../lib/installProbe";
import SandboxErrorState from "./SandboxErrorState";

/** Row-shaped placeholders where the rows will land, never a spinner. */
export function LoadingRows({ rows = 4, label = "Loading" }) {
  return (
    <ContentSkeleton
      variant="rows"
      rows={rows}
      label={label}
      data-testid="sandbox-loading"
    />
  );
}

LoadingRows.propTypes = { rows: PropTypes.number, label: PropTypes.string };

/**
 * Probe failures that say nothing about Sandboxes: the gateway's readiness
 * check did not answer OK (a deployment can answer it 401 while the sandbox
 * routes work), or the probe itself broke. The page still makes its own sandbox
 * call, which carries a minted assertion, and shows that call's answer.
 */
const PROBE_ONLY_FAILURES = new Set([
  "gateway_unavailable",
  "session_probe_failed",
]);

const CHECK_SIGN_IN_CODES = new Set([
  "session_exchange_unavailable",
  "invalid_session_exchange_response",
]);

function Gate({ children, fallbackFrame, renderAbsent }) {
  const session = useOmegaSession();
  const reauth = useGateReauth(session);
  const notReady =
    session.state !== "checking" && session.state !== OMEGA_STATE.READY;
  // With `renderAbsent`, a session that isn't ready first asks whether this
  // install runs an Omega gateway at all. Only the install's own confirmed
  // "no gateway" answer replaces the session panel; anything else keeps it.
  const install = useOmegaInstall(Boolean(renderAbsent) && notReady);
  const absent = useRef(false);
  if (!renderAbsent || session.state === OMEGA_STATE.READY)
    absent.current = false;
  else if (notReady && install.state !== "idle" && install.state !== "checking")
    // Only a contradicting answer clears a confirmed absence; an unreadable
    // recheck keeps it (its failure shows in the result slot).
    absent.current =
      install.state === "absent"
        ? true
        : install.state === "present"
          ? false
          : absent.current;
  const probeOnly =
    session.state === OMEGA_STATE.UNAVAILABLE &&
    PROBE_ONLY_FAILURES.has(session.code);
  const waitingInstall =
    Boolean(renderAbsent) &&
    notReady &&
    (install.state === "idle" || install.state === "checking");
  const showingError =
    !absent.current &&
    session.state !== "checking" &&
    session.state !== OMEGA_STATE.READY &&
    !waitingInstall &&
    !probeOnly;
  const proxyExpired = useSignInExpiredCheck(
    showingError &&
      session.signInExpired === undefined &&
      CHECK_SIGN_IN_CODES.has(session.code),
  );
  // Hold the confirmed answer while Check again asks the session again.
  if (absent.current && (notReady || session.state === "checking"))
    return renderAbsent({ session, install });
  if (session.state === "checking") return fallbackFrame(<LoadingRows />);
  if (waitingInstall) return fallbackFrame(<LoadingRows />);
  if (!probeOnly && session.state !== OMEGA_STATE.READY) {
    return fallbackFrame(
      <SandboxErrorState
        error={{
          state: session.state,
          code: session.code,
          title: session.title ?? null,
          message: session.message,
          retryAfter: session.retryAfter ?? null,
          ...(session.signInExpired || proxyExpired
            ? { signInExpired: true }
            : {}),
        }}
        onRetry={session.recheck}
        reauth={isReauthNeeded(session) ? reauth : null}
      />,
    );
  }
  return (
    <>
      <ReauthNotice />
      {children}
    </>
  );
}

Gate.propTypes = {
  children: PropTypes.node,
  fallbackFrame: PropTypes.func.isRequired,
  renderAbsent: PropTypes.func,
};

/**
 * Renders the tab when this browser session can use Omega in the selected
 * workspace (the platform's useOmegaSession: a minted customer assertion
 * plus a live gateway), and also when only the gateway check failed: the
 * tab's own call then says what is wrong. Every other state is a calm panel.
 * It also holds the page's way to confirm it's them (shared/reauth), for the
 * panel here and for a page that is open already.
 */
export default function SessionGate({
  children,
  fallbackFrame = (node) => node,
  renderAbsent = null,
}) {
  return (
    <OmegaReauth>
      <Gate fallbackFrame={fallbackFrame} renderAbsent={renderAbsent}>
        {children}
      </Gate>
    </OmegaReauth>
  );
}

SessionGate.propTypes = {
  children: PropTypes.node,
  /** Wraps the gate's own states (loading, refused, unavailable) in the page frame. */
  fallbackFrame: PropTypes.func,
  /**
   * `({ session, install }) => node` for an install whose own edge confirms no
   * Omega gateway runs there (useOmegaInstall "absent"). Unset: never asked.
   */
  renderAbsent: PropTypes.func,
};
