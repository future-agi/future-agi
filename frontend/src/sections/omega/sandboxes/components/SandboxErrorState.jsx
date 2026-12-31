/* eslint-disable react-refresh/only-export-components */
import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";

import {
  OMEGA_STATE,
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
  isCustomerSafe,
  isSignInUnconfirmed,
  refusalEntry,
} from "src/sections/omega/shared";
import {
  defaultMessage,
  isReauthNeeded,
} from "src/sections/omega/shared/omegaStates";
import ReauthButtons from "src/sections/omega/shared/reauth/ReauthButtons";
import { useOmegaReauth } from "src/sections/omega/shared/reauth/reauthContext";

import {
  OFF_SERVICE_ANSWER,
  sandboxServiceFacts,
  shareableOffReason,
} from "../lib/offStateCopy";
import {
  SANDBOXES_UNAVAILABLE,
  isSandboxMachineDown,
  isSandboxMachineRefused,
  isSandboxesOff,
  OFF_LINE_ADMIN,
  OFF_LINE_MEMBER,
  OFF_REASON_TITLE,
  OFF_TITLE,
  customerSentences,
} from "../lib/offerCopy";
import { useCanEditSandboxSettings } from "../lib/settingsRole";
import SandboxesOffState from "./SandboxesOffState";
import StatePanel from "./StatePanel";

/**
 * Sandboxes are off on this deployment (EE answers the list and settings 200
 * with a create refusal coded `sandboxes_unavailable` and every other sandbox
 * route 409 with that code; an older EE answered 503). These messages name no
 * cause: EE's default, Future AGI's copy for the code (omegaReasons.js), the
 * stock line an error with no message carries, and EE's reason on a
 * deployment that runs sandboxes on its sandbox machine only. The page then
 * says what is missing; a message that names a cause a customer may read is
 * the body instead.
 */
const GENERIC_OFF_MESSAGES = new Set([
  "Sandboxes are not enabled on this deployment.",
  refusalEntry(SANDBOXES_UNAVAILABLE)?.message,
  defaultMessage(OMEGA_STATE.UNAVAILABLE),
]);

// A message that only says the service is unavailable names no cause either
// (a proxy's or a server's stock 503 text, "Service unavailable.").
const NAMES_NO_CAUSE =
  /^(the )?(service|server|sandboxes?) (is |are )?unavailable\.?$/i;

// Stock response openings from deployed versions don't identify a cause
// (r9's list, kept independent of the headings shown now).
const GENERIC_OFF_OPENINGS = [
  "sandboxes aren't set up on this deployment",
  "sandboxes aren't available on this deployment",
  "sandboxes are not available on this deployment",
  "sandboxes aren't set up",
];
// Today's headings as whole messages: one that goes on to name a cause
// ("... because maintenance is in progress") is that cause, not boilerplate.
const GENERIC_OFF_SENTENCES = new Set([
  "sandboxes are off on this deployment",
  "sandboxes are unavailable on this deployment",
]);
const opensWithGenericOffMessage = (message) => {
  const text = message.trim().toLowerCase();
  return (
    GENERIC_OFF_SENTENCES.has(text.replace(/\.$/, "")) ||
    GENERIC_OFF_OPENINGS.some((opening) => text.startsWith(opening))
  );
};

/** The deployment's reason when a customer may read it (and it says something), else "". */
function offReason(message) {
  return typeof message === "string" &&
    isCustomerSafe(message) &&
    !GENERIC_OFF_MESSAGES.has(message.trim()) &&
    !NAMES_NO_CAUSE.test(message.trim()) &&
    !opensWithGenericOffMessage(message)
    ? customerSentences(message)
    : "";
}

/**
 * The cause EE gave for an off answer: the family the adapter classified from
 * the response's `cause` or `reason` (`sandboxesFacts.reasonFamily`, such as
 * product_withheld or remote_only), else a structured reason the error itself
 * carries. Never the error's prose.
 */
export function offCause(error) {
  return (
    [
      error?.sandboxesFacts?.reasonFamily,
      error?.facts?.reasonFamily,
      error?.reason,
      error?.cause,
    ].find((value) => typeof value === "string" && value.trim()) ?? null
  );
}

/**
 * Sandboxes are not set up on this deployment, in the same words wherever it
 * shows: the list, Settings, a sandbox's page or its Files tab. `message` is
 * the deployment's reason, kept only when a customer may read it.
 *
 * - With that reason, the title says sandboxes aren't available on this
 *   deployment and the reason is the body: the page doesn't know a host is
 *   missing then.
 * - A 503 (`fromError`) without a recognized reason reports what the service
 *   answered. The off-state page puts any action the viewer can use below it.
 * - Otherwise no sandbox host is connected: "Sandboxes aren't set up here".
 *
 * `canEdit` (the reader can edit sandbox settings) picks the next step: the
 * setup docs, or a request to copy for an administrator. `off.reason` says the
 * cause is not a missing host, so the docs are "Learn more", not host setup.
 */
export function unavailableCopy(
  message,
  { canEdit = false, fromError = false, cause = null } = {},
) {
  // Check canonical structured causes/reasons (e.g. product_withheld,
  // remote_only) before falling back to generic/prose filtering.
  const canonical =
    shareableOffReason(cause) || shareableOffReason(message) || null;
  // A legacy 503 can carry arbitrary upstream prose. Only a recognized
  // reason can displace the generic status and Updates action.
  const reason = canonical || (fromError ? null : offReason(message));
  if (reason || fromError)
    return {
      icon: "box",
      title: OFF_REASON_TITLE,
      description: reason || OFF_SERVICE_ANSWER,
      // `details`: the reason an admin's Copy details sends on.
      off: { canEdit: Boolean(canEdit), reason: true, details: reason || null },
    };
  return {
    icon: "box",
    title: OFF_TITLE,
    description: canEdit ? OFF_LINE_ADMIN : OFF_LINE_MEMBER,
    off: { canEdit: Boolean(canEdit), reason: false },
  };
}

/**
 * Failures that carry no answer from Sandboxes itself: the browser got no
 * reply (`network_error`), the gateway could not reach the sandbox service and
 * said so, or whatever answered sent no code at all (a bare 502 from a proxy).
 * A coded answer (a refusal, sandboxes off, a rate limit) keeps its own copy.
 */
const NO_ANSWER_CODES = new Set([
  "network_error",
  "omega_remote_unreachable",
  "omega_remote_timeout",
  "omega_gateway_failure",
]);
const isNoAnswer = (error) => !error?.code || NO_ANSWER_CODES.has(error.code);

/**
 * Refusals whose copy says to reload the page: a reload mints a fresh key for
 * the current role and workspace. Matched on the code, never on the words, so
 * a copy edit cannot drop the button. `omega_scope_mismatch` narrowed by a
 * reason reads differently (ROLE_FLOOR, OTHER_WORKSPACE) and asks for no
 * reload.
 */
const RELOAD_CODES = new Set([
  "role_out_of_date",
  "omega_scope_mismatch",
  "session_exchange_refused",
  "unauthorized",
]);
const NO_RELOAD_REASONS = new Set(["role_below_floor", "scope_pivot"]);
const asksForReload = (error) =>
  RELOAD_CODES.has(error?.code) && !NO_RELOAD_REASONS.has(error?.reason);

/**
 * The sign-in copy says to try again in a moment, so its action asks again
 * (each request carries a fresh key) instead of reloading the page. EE's
 * workspace routes send `unauthenticated` as a 401 or a 403 with that copy;
 * the 401 is caught by isSignInUnconfirmed, the 403 only here.
 */
const signInCopy = (error, action) => ({
  icon: "lock",
  title: error.title || "Omega couldn't confirm your sign-in",
  description: error.message || null,
  ...action,
});

/**
 * Copy for a failed Omega call. The heading is the failure's own Future AGI
 * title when it has one ("Viewers can't use Omega", "This sandbox is private
 * to its creator"), else ours; the body is the failure's message, so the page
 * never paraphrases a refusal.
 */
export function errorCopy(
  error,
  { notFoundTitle = "Sandbox not found", canEdit = false, needed = false } = {},
) {
  if (error?.signInExpired) {
    return {
      icon: "lock",
      title: SIGN_IN_EXPIRED_TITLE,
      description: SIGN_IN_EXPIRED_DESCRIPTION,
      reload: true,
      reloadLabel: SIGN_IN_EXPIRED_ACTION,
    };
  }
  const state = error?.state;
  const message = error?.message || null;
  if (state === OMEGA_STATE.SIGNED_OUT) {
    return {
      icon: "lock",
      title: "You're signed out",
      description: message,
      signIn: true,
    };
  }
  // Still signed in, but Omega wants a recent check that it's them. The way to
  // confirm is the strip above the page, which shows only while `needed`.
  if (isReauthNeeded(error)) {
    return {
      icon: "lock",
      title: "This page needs a recent sign-in check",
      ...(needed
        ? { description: "Use the button at the top of the page." }
        : { description: defaultMessage(OMEGA_STATE.REAUTH), retry: true }),
    };
  }
  // EE refused the delegated Future AGI session for this route family (its
  // host-assertion route cap), which is a deployment gap, not the user's role.
  if (
    state === OMEGA_STATE.REFUSED &&
    (error?.code === "host_delegation_scope_denied" ||
      error?.code === "host_delegation_scope_unavailable")
  ) {
    return {
      icon: "cloudOff",
      title: "Sandboxes can't be opened in this workspace",
      description:
        "Omega refused this Future AGI session for sandboxes. Nothing was created or changed. If this keeps happening, contact Future AGI support.",
    };
  }
  // A 401 that a fresh key did not cure: the sign-in, not the role. One whose
  // own copy says to reload keeps Reload.
  if (isSignInUnconfirmed(error)) {
    return signInCopy(
      error,
      RELOAD_CODES.has(error.code) ? { reload: true } : { retry: true },
    );
  }
  if (state === OMEGA_STATE.REFUSED && error?.code === "unauthenticated") {
    return signInCopy(error, { retry: true });
  }
  if (state === OMEGA_STATE.REFUSED) {
    return {
      icon: "lock",
      title: error?.title || "You don't have access to Sandboxes here",
      description: message,
      reload: asksForReload(error),
    };
  }
  if (state === OMEGA_STATE.NOT_FOUND) {
    return {
      icon: "box",
      title: notFoundTitle,
      description: "It doesn't exist in this workspace, or it was deleted.",
    };
  }
  // Sandboxes switched off: EE answers 409 (an older EE, 503) with no sandbox
  // machine reason, and waiting will not change that.
  if (isSandboxesOff(error))
    return unavailableCopy(message, {
      canEdit,
      fromError: error.status === 503,
      cause: offCause(error),
    });
  // The sandbox machine's own words here are for whoever runs the deployment.
  if (isSandboxMachineRefused(error)) {
    return {
      icon: "cloudOff",
      title: "Sandboxes are temporarily unavailable.",
      description: "If this keeps happening, contact Future AGI support.",
    };
  }
  if (
    isSandboxMachineDown(error) ||
    (state === OMEGA_STATE.UNAVAILABLE && isNoAnswer(error))
  ) {
    return {
      icon: "cloudOff",
      title: "Sandboxes can't be reached right now.",
      description: "This page didn't get an answer. Try again in a moment.",
      retry: true,
    };
  }
  if (state === OMEGA_STATE.UNAVAILABLE) {
    return {
      icon: "cloudOff",
      title: "Omega can't complete this request right now.",
      description: message,
      retry: true,
    };
  }
  return {
    icon: "box",
    title: error?.title || "Sandboxes couldn't complete this request",
    description:
      message ||
      "Try again. If it keeps happening, contact Future AGI support.",
    retry: true,
  };
}

export default function SandboxErrorState({
  error,
  onRetry,
  notFoundTitle,
  action,
  compact,
  canEdit,
  reauth,
}) {
  // Sandboxes off with no data to say who may edit settings: the role decides.
  const mayEdit = useCanEditSandboxSettings(canEdit);
  const { needed, signIn } = useOmegaReauth();
  const copy = errorCopy(error, { notFoundTitle, canEdit: mayEdit, needed });
  if (copy.off && !action) {
    return (
      <SandboxesOffState
        title={copy.title}
        description={copy.description}
        canEdit={copy.off.canEdit}
        hasReason={copy.off.reason}
        details={copy.off.details}
        olderServer={!copy.off.details ? sandboxServiceFacts(error) : null}
        testId="sandbox-error-state"
      />
    );
  }
  return (
    <StatePanel
      testId="sandbox-error-state"
      compact={compact}
      icon={copy.icon}
      title={reauth ? reauth.copy.title : copy.title}
      description={reauth ? reauth.copy.body : copy.description}
      action={
        action ||
        (reauth ? (
          <Box
            sx={{
              display: "flex",
              flexWrap: "wrap",
              justifyContent: "center",
              gap: 1,
            }}
          >
            <ReauthButtons
              action={reauth.action}
              secondaryAction={reauth.secondaryAction}
              testId="omega-reauth"
              isPrimary
            />
          </Box>
        ) : copy.signIn && signIn ? (
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={signIn}
            data-testid="sandbox-sign-in"
          >
            Sign in
          </Button>
        ) : copy.reload ? (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => window.location.reload()}
          >
            {copy.reloadLabel || "Reload"}
          </Button>
        ) : copy.retry && onRetry ? (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={onRetry}
          >
            Try again
          </Button>
        ) : null)
      }
    />
  );
}

SandboxErrorState.propTypes = {
  error: PropTypes.object,
  onRetry: PropTypes.func,
  notFoundTitle: PropTypes.string,
  action: PropTypes.node,
  compact: PropTypes.bool,
  /**
   * The reader can edit sandbox settings (picks the off state's next step);
   * unset when no data says, and then the reader's role decides.
   */
  canEdit: PropTypes.bool,
  /** The gate's: the words and the buttons to confirm with (useGateReauth). */
  reauth: PropTypes.shape({
    copy: PropTypes.object.isRequired,
    action: PropTypes.object.isRequired,
    secondaryAction: PropTypes.object,
  }),
};
