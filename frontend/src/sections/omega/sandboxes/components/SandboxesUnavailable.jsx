/* eslint-disable react-refresh/only-export-components */
import React, { useRef } from "react";
import PropTypes from "prop-types";
import { isCancelledError } from "@tanstack/react-query";

import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useWorkspace } from "src/contexts/WorkspaceContext";

import { SANDBOXES_UNAVAILABLE, isSandboxesOff } from "../lib/offerCopy";
import { sandboxServiceFacts } from "../lib/offStateCopy";
import { recoveryCopy } from "../lib/recovery";
import {
  useCanEditSandboxSettings,
  useMayEditSandboxSettings,
} from "../lib/settingsRole";
import { recoveryBundleType } from "./OffActions";
import { offCause, unavailableCopy } from "./SandboxErrorState";
import SandboxesOffState from "./SandboxesOffState";

/**
 * Whether a list or settings read says sandboxes are not set up on this
 * deployment: `{ reason }` when it does, else null. EE answers both reads 200
 * with `caps.createRefusal.code` "sandboxes_unavailable" (and an empty list);
 * older EE versions answered with a coded 409 or 503. Decided by the code
 * and, for an error, its status and reason, never by the running limit or
 * the sizes on offer. `canEdit` is whether the reader can edit sandbox settings
 * (`caps.settings.canEdit`; Settings also sends it at the top level), or null
 * when an error came back with no data to say, for the reader's role to decide.
 * `fromError` carries structured diagnostic facts when the answer was a 503
 * (the same rule `errorCopy` uses on a sandbox's page). `cause` is the cause
 * EE named (an error's classified family, or `createRefusal.cause`), so the
 * page and the copied text keep it even when the message names none.
 */
export function sandboxesUnavailable({ data, error, errorUpdatedAt } = {}) {
  // A failed refetch can still carry data from a previous successful read.
  // An "off" error is the answer, not a fresh confirmation of the old data;
  // any other failed read leaves the last answer in place.
  if (isSandboxesOff(error))
    return {
      reason: error.message ?? null,
      cause: offCause(error),
      canEdit: null,
      // A 503 can report only that the service did not give a cause.
      fromError: sandboxServiceFacts(error, errorUpdatedAt),
    };
  if (error && !data) return null;
  const refusal = data?.caps?.createRefusal;
  // Only the deployment itself having no sandbox host is "not set up". A
  // refused size or template means nothing can be created with these settings.
  if (
    refusal?.code === SANDBOXES_UNAVAILABLE &&
    (!refusal.field || refusal.field === "deployment")
  )
    return {
      reason: refusal.reason ?? null,
      cause:
        [refusal.cause, data.facts?.reasonFamily].find(
          (value) => typeof value === "string" && value.trim(),
        ) ?? null,
      canEdit: Boolean(data.caps.settings?.canEdit ?? data.canEdit),
    };
  return null;
}

/**
 * `sandboxesUnavailable(query)` that holds through a read again. With no data
 * (an older EE's 503), TanStack Query puts a refetch back to "pending" and
 * drops the error, so the off answer would vanish while the read is in flight:
 * the page would flash loading rows on every poll, and Check again would
 * unmount before it could say what it found. While such a read is in flight,
 * or paused because the browser is offline (fetchStatus "paused", so not
 * isFetching), the last off answer stands, and so does a read that failed for
 * another reason. Once data arrives or another answer settles, the query
 * decides again, and a first read that never said "off"
 * still loads.
 */
export function useSandboxesUnavailable(query) {
  const last = useRef(null);
  // A failed read has not shown that anything changed. Its cached data can
  // even predate a newer off error, so keep the last displayed answer first.
  if (query.error && !isSandboxesOff(query.error) && last.current)
    return last.current;
  const now = sandboxesUnavailable(query);
  const holding = !now && query.fetchStatus !== "idle" && !query.data;
  if (now) last.current = now;
  else if (!holding) last.current = null;
  return last.current;
}

// A poll with the same answer need not retire a check. The time on the
// result describes the manual read, not the most recent poll.
function offAnswerKey(reason, fromError, cause) {
  return JSON.stringify([
    reason ?? null,
    cause ?? null,
    fromError?.status,
    fromError?.code,
    fromError?.message,
    fromError?.hasMessage,
    fromError?.version,
  ]);
}

/**
 * The page's answer when this deployment has no sandbox host: a calm, normal
 * state, not an error, with nothing to retry or create, and one next step: the
 * setup docs for someone who can edit sandbox settings, else a request they can
 * copy for their administrator. With no `canEdit` from the data, the reader's
 * role decides.
 */
export function useListRecoveryViewer(canEdit, updatesAllowed) {
  const { user, role: authWorkspaceRole } = useSafeAuthContext() || {};
  const workspace = useWorkspace() || {};
  const byRole = useMayEditSandboxSettings();
  const workspaceRole =
    workspace.currentWorkspaceRole ??
    authWorkspaceRole ??
    user?.organization_role;
  const normalized =
    typeof workspaceRole === "string"
      ? workspaceRole.trim().toLowerCase()
      : null;
  const role = ["owner", "workspace_owner"].includes(normalized)
    ? "owner"
    : ["admin", "workspace_admin"].includes(normalized)
      ? "admin"
      : normalized
        ? "member"
        : null;
  return {
    canEdit: byRole && canEdit !== false,
    canOpenUpdates: updatesAllowed === true,
    role,
    workspaceName:
      workspace.currentWorkspaceDisplayName ||
      workspace.currentWorkspaceName ||
      null,
  };
}

export default function SandboxesUnavailable({
  recovery,
  evidence,
  viewer,
  ...legacy
}) {
  if (!recovery) return <LegacyUnavailable {...legacy} />;
  return (
    <SandboxesOffState
      testId="sandboxes-unavailable"
      recovery={recovery}
      actionHelp={
        recovery.model
          ? recoveryCopy.actionHelp(evidence, viewer, recovery.model)
          : undefined
      }
      initialChecked={
        recovery.model ? recoveryCopy.initialChecked(evidence) : undefined
      }
    />
  );
}

function LegacyUnavailable({
  reason,
  cause = null,
  canEdit,
  fromError = null,
  onCheckAgain,
}) {
  const mayEdit = useCanEditSandboxSettings(canEdit);
  const copy = unavailableCopy(reason, {
    canEdit: mayEdit,
    fromError: Boolean(fromError),
    cause,
  });
  const getCheckOutcome = (response) => {
    const error = response?.error;
    // Refetch throws on cancellation so a replacement cannot pass cached
    // data off as the answer to this click.
    if (isCancelledError(error)) return null;
    const at =
      (error ? response.errorUpdatedAt : response?.dataUpdatedAt) || Date.now();
    if (error && !isSandboxesOff(error)) return { failure: error, at };
    const answer = sandboxesUnavailable(response);
    if (!answer) return null;
    const { off } = unavailableCopy(answer.reason, {
      fromError: Boolean(answer.fromError),
      cause: answer.cause,
    });
    return {
      answerKey: offAnswerKey(answer.reason, answer.fromError, answer.cause),
      cause: !off.reason ? "noHost" : off.details ? "reason" : "olderServer",
      reason: off.details,
      status: answer.fromError?.status,
      at,
    };
  };
  return (
    <SandboxesOffState
      testId="sandboxes-unavailable"
      title={copy.title}
      description={copy.description}
      canEdit={copy.off.canEdit}
      hasReason={copy.off.reason}
      details={copy.off.details}
      olderServer={!copy.off.details ? fromError : null}
      onCheckAgain={onCheckAgain}
      getCheckOutcome={getCheckOutcome}
      answerKey={offAnswerKey(reason, fromError, cause)}
    />
  );
}

SandboxesUnavailable.propTypes = {
  recovery: recoveryBundleType,
  evidence: PropTypes.object,
  viewer: PropTypes.object,
};

LegacyUnavailable.propTypes = {
  /** The deployment's reason; shown only when a customer may read it. */
  reason: PropTypes.string,
  /** The cause EE named (product_withheld, remote_only, ...), when it named one. */
  cause: PropTypes.string,
  /** The reader can edit sandbox settings; unset, the reader's role decides. */
  canEdit: PropTypes.bool,
  /** Structured facts from a 503; never the raw error object. */
  fromError: PropTypes.shape({
    status: PropTypes.number.isRequired,
    code: PropTypes.string,
    message: PropTypes.string,
    hasMessage: PropTypes.bool,
    version: PropTypes.string,
    checkedAt: PropTypes.number,
  }),
  /** Reads the page's data again; offered to someone who can set up a host. */
  onCheckAgain: PropTypes.func,
};
