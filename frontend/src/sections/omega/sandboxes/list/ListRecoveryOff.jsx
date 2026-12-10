import React, { useEffect, useLayoutEffect, useRef } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import { useNavigate } from "react-router-dom";

import { useHostUpdateAccess } from "src/api/hostUpdates/host-update-status";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { paths } from "src/routes/paths";
import { SELF_HOST_DOCS } from "src/sections/omega/hub/components/UploadsUnavailable";

import { useScope } from "../api/queries";
import {
  rememberRecoveryReturn,
  useRecoveryFocusReturn,
} from "../components/OffActions";
import RecoveryPanel from "../components/RecoveryPanel";
import SandboxesUnavailable from "../components/SandboxesUnavailable";
import { sandboxSettingsHref } from "../lib/links";
import { recoveryCopy } from "../lib/recovery";
import { useMayEditSandboxSettings } from "../lib/settingsRole";
import { useListRecovery } from "../lib/useListRecovery";

/** The viewer the resolver projects the answer through. */
function useRecoveryViewer(answer, updatesAllowed) {
  const { user, role: authRole } = useSafeAuthContext() || {};
  const workspace = useWorkspace() || {};
  const byRole = useMayEditSandboxSettings();
  const reported = answer?.viewerCanEdit;
  const isDeploymentOff = answer?.wire?.marker === "deployment-off";
  const canEdit = isDeploymentOff
    ? Boolean(reported === true || byRole)
    : typeof reported === "boolean"
      ? reported
      : byRole;
  const rawRole = String(
    workspace?.currentWorkspaceRole ?? authRole ?? user?.organization_role ?? "",
  )
    .trim()
    .toLowerCase();
  const role = ["owner", "workspace_owner"].includes(rawRole)
    ? "owner"
    : ["admin", "workspace_admin"].includes(rawRole)
      ? "admin"
      : rawRole || null;
  return {
    canEdit,
    canOpenUpdates: Boolean(canEdit && updatesAllowed),
    role,
    workspaceName:
      workspace?.currentWorkspaceDisplayName ||
      workspace?.currentWorkspaceName ||
      null,
  };
}

/**
 * Binds the redesign's navigation actions: the setup guide (a new tab), the
 * Updates page, a Settings card and the host's own sign-in. Sign-in and
 * Updates record where focus returns (the same intent the recovery owner
 * consumes for this route and workspace only).
 */
function useRecoveryActions(onOpenedSetup) {
  const navigate = useNavigate();
  const { authenticated, logout } = useSafeAuthContext();
  const { currentWorkspaceId } = useWorkspace() || {};
  const signingIn = useRef(false);
  return (action) => {
    if (action.target === "setup-guide") {
      window.open(SELF_HOST_DOCS, "_blank", "noopener,noreferrer");
      onOpenedSetup?.();
    } else if (action.target === "updates") {
      rememberRecoveryReturn("open-updates", currentWorkspaceId);
      navigate(paths.dashboard.settings.updates);
    } else if (action.target === "sizes" || action.target === "templates") {
      navigate(sandboxSettingsHref(action.target));
    } else if (action.target === "sign-in") {
      if (signingIn.current) return;
      signingIn.current = true;
      // The host's own sign-in: end the stale session if one is still held,
      // then sign in and come back to this page (auth-guard's returnTo, only
      // ever a same-origin path).
      const returnTo = rememberRecoveryReturn("sign-in", currentWorkspaceId);
      Promise.resolve(authenticated ? logout?.() : undefined)
        .catch(() => {})
        .finally(() => {
          window.location.assign(
            `${paths.auth.jwt.login}?${new URLSearchParams({ returnTo })}`,
          );
        });
    }
  };
}

/**
 * The redesigned recovery screen for a model that already passed
 * `guardRecovery` for this `evidence` and `viewer`. Callers never pass a raw
 * `resolveRecovery` result: the guard is what keeps another workspace's or an
 * older read's model, and any unverified reason, off the screen.
 */
export function GuardedRecoveryPanel({
  model,
  evidence,
  viewer,
  checking = false,
  onCheckAgain,
  onOpenedSetup,
}) {
  const root = useRef(null);
  const guideOpen = useRef(false);
  const onAction = useRecoveryActions(() => {
    guideOpen.current = true;
    onOpenedSetup?.();
  });
  // A sign-in or Updates return for this route and workspace lands on its
  // own action (or Check again); a guarded model is always allowed to take it.
  useRecoveryFocusReturn(root, true);
  // Back from the setup guide's tab: focus the guide, else Check again.
  useEffect(() => {
    const restore = () => {
      if (!guideOpen.current) return;
      guideOpen.current = false;
      const panel = root.current;
      (
        panel?.querySelector('[data-recovery-action="open-setup-guide"]') ||
        panel?.querySelector('[data-recovery-action="check-again"]') ||
        panel?.querySelector("[data-recovery-heading]")
      )?.focus();
    };
    window.addEventListener("focus", restore);
    return () => window.removeEventListener("focus", restore);
  }, []);
  // A newer answer removed the guide while its tab is open: the panel's own
  // rule has just focused the heading (child layout effects run first), but
  // the guide's return target is Check again. The page may never lose focus
  // to the guide's tab, so this cannot wait for the window focus event. Only
  // the removal of the focused guide itself moves focus: a heading the viewer
  // focused themselves stays put. The guide stays open: if it comes back
  // before the viewer does, their return still lands on it.
  const lastFocused = useRef(null);
  const actionIds = [model.primary, ...(model.secondary ?? [])]
    .filter(Boolean)
    .map(({ id }) => id)
    .join(",");
  useLayoutEffect(() => {
    const removed = lastFocused.current;
    if (!removed || removed.isConnected) return;
    // This answer's removal is handled here, whichever way it goes.
    lastFocused.current = null;
    if (!guideOpen.current) return;
    if (removed.getAttribute?.("data-recovery-action") !== "open-setup-guide")
      return;
    const panel = root.current;
    if (panel?.querySelector('[data-recovery-action="open-setup-guide"]'))
      return;
    const heading = panel?.querySelector("[data-recovery-heading]");
    if (!heading || document.activeElement !== heading) return;
    const check = panel.querySelector('[data-recovery-action="check-again"]');
    check?.focus();
  }, [actionIds]);
  const actionHelp = recoveryCopy.actionHelp(evidence, viewer, model);
  // The host explainer is admin help (SPEC §3.3 "C1 A help").
  const help =
    viewer.canEdit === true ? actionHelp : { ...actionHelp, host: null };
  return (
    <Box
      ref={root}
      onFocus={(event) => {
        // The panel's own move to the heading keeps the removed control.
        const removed = lastFocused.current?.isConnected === false;
        if (removed && event.target.hasAttribute?.("data-recovery-heading"))
          return;
        lastFocused.current = event.target;
      }}
      sx={{ display: "flex", flex: 1, minWidth: 0 }}
    >
      <RecoveryPanel
        model={model}
        help={help}
        initialChecked={recoveryCopy.initialChecked(evidence)}
        checking={checking}
        onCheckAgain={onCheckAgain}
        onAction={onAction}
      />
    </Box>
  );
}

GuardedRecoveryPanel.propTypes = {
  /** A `guardRecovery` model (never a fallback) with a non-ready cause. */
  model: PropTypes.object.isRequired,
  evidence: PropTypes.object.isRequired,
  viewer: PropTypes.object.isRequired,
  checking: PropTypes.bool,
  onCheckAgain: PropTypes.func.isRequired,
  onOpenedSetup: PropTypes.func,
};

function ListRecoveryView({
  list = null,
  answer,
  reread,
  updatesAllowed,
  renderFrame,
}) {
  const workspaceId = useScope();
  const viewer = useRecoveryViewer(answer, updatesAllowed);
  const recovery = useListRecovery(list, answer, viewer, workspaceId, reread);
  const { model, fallback, evidence } = recovery;
  if (fallback || !model?.cause) {
    // The guard refused the model: the neutral shell, with Check again only.
    return renderFrame(
      null,
      <SandboxesUnavailable
        recovery={{
          model: null,
          fallback: true,
          checking: recovery.checking,
          onCheck: recovery.checkAgain,
          surface: "list",
          scopeKey: JSON.stringify([workspaceId, "list", 1]),
        }}
        evidence={evidence}
        viewer={viewer}
      />,
    );
  }
  return renderFrame(
    model,
    <GuardedRecoveryPanel
      model={model}
      evidence={evidence}
      viewer={viewer}
      checking={recovery.checking}
      onCheckAgain={recovery.checkAgain}
      onOpenedSetup={() => recovery.setOpenedSetup(true)}
    />,
  );
}

ListRecoveryView.propTypes = {
  list: PropTypes.object,
  answer: PropTypes.object.isRequired,
  reread: PropTypes.func,
  updatesAllowed: PropTypes.bool,
  renderFrame: PropTypes.func.isRequired,
};

function WithUpdatesAccess(props) {
  const { allowed } = useHostUpdateAccess();
  return <ListRecoveryView {...props} updatesAllowed={Boolean(allowed)} />;
}

/**
 * The Sandboxes page for a recovery answer this component owns itself (the
 * Standalone install with no Omega gateway): the redesigned recovery screen
 * from the guarded `resolveRecovery` model. `renderFrame(model, panel)` wraps
 * the panel in the page frame; `model` is null when the guard refused it.
 * The list read's own answers render through `GuardedRecoveryPanel` from the
 * list page's recovery owner instead.
 */
export default function ListRecoveryOff(props) {
  const { authenticated } = useSafeAuthContext();
  const { isReady } = useOrganization();
  // Standalone and unsigned renders cannot use Updates; use the Updates
  // page's own gate once the viewer has an organization session.
  return authenticated && isReady ? (
    <WithUpdatesAccess {...props} />
  ) : (
    <ListRecoveryView {...props} updatesAllowed={false} />
  );
}

ListRecoveryOff.propTypes = {
  /** The list query; Check again reads it again unless `reread` is given. */
  list: PropTypes.object,
  answer: PropTypes.object.isRequired,
  /** Resolves `{ answer }`, `{ failure }` or `{ cancelled: true }`. */
  reread: PropTypes.func,
  renderFrame: PropTypes.func.isRequired,
};
