// Whether this user may open Omega Console in the current workspace (CP P10).
//
// The session exchange decides (futureagi/accounts/omega_session.py
// delegation_role): organization owner (15) and admin (8) may; an
// organization member (3) or operator (2) may with a workspace operator (2),
// member (3) or admin (8) grant; everyone else, viewers included, is refused
// with 403 omega_viewer_not_admitted. The host mirrors that rule from the
// levels it already holds, so a viewer sees "Ask an admin for access" on the
// product switcher and no frame on the Console page, without a sign-in
// attempt.
//
// An operator (2, as the organization or the workspace role) gets a key from
// the exchange, and the Omega gateway lets no operator through
// (services/omega-gateway/src/assertion.mjs, CUSTOMER_ROLES). So the page
// treats the role as closed too, and calls it by its own name.
//
// The exchange stays the authority: a 403 viewer refusal is remembered for
// the workspace (in memory only) and overrides the levels, and a levels-based
// "viewer" is only a prediction the page can check again. Unknown levels
// (not loaded yet) are never read as a refusal.
import { useSyncExternalStore } from "react";

import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";

export const CONSOLE_ACCESS = Object.freeze({
  UNKNOWN: "unknown",
  ALLOWED: "allowed",
  VIEWER: "viewer",
  OPERATOR: "operator",
});

/** Whether this access is known to be none: a viewer or an operator. */
export const isConsoleClosed = (access) =>
  access === CONSOLE_ACCESS.VIEWER || access === CONSOLE_ACCESS.OPERATOR;

/** What the product switcher says under Omega Console for whoever may not open it. */
export const VIEWER_SWITCHER_DETAIL = "Ask an admin for access";

const LEVEL = Object.freeze({
  OWNER: 15,
  ADMIN: 8,
  MEMBER: 3,
  OPERATOR: 2,
});
const WORKSPACE_GRANTS = new Set([LEVEL.MEMBER, LEVEL.ADMIN]);
// The exchange reads the workspace seat alone, but user-info's ws_level is
// never below the organization level: only the role text names a Viewer or an
// Operator seat.
const VIEWER_LEVEL = 1;
const SEAT_LEVELS = new Map([
  ["workspace_viewer", VIEWER_LEVEL],
  ["Workspace Viewer", VIEWER_LEVEL],
  ["Viewer", VIEWER_LEVEL],
  ["workspace_operator", LEVEL.OPERATOR],
  ["Workspace Operator", LEVEL.OPERATOR],
  ["Operator", LEVEL.OPERATOR],
]);

const toLevel = (value) => {
  if (value === null || value === undefined || value === "") return null;
  const level = typeof value === "number" ? value : Number(value);
  return Number.isInteger(level) ? level : null;
};

/** The exchange's rule on the host's levels; UNKNOWN when it cannot tell. */
export function consoleAccessFor(orgLevel, wsLevel) {
  const org = toLevel(orgLevel);
  if (org === null) return CONSOLE_ACCESS.UNKNOWN;
  if (org === LEVEL.OWNER || org === LEVEL.ADMIN) return CONSOLE_ACCESS.ALLOWED;
  if (org === LEVEL.MEMBER) {
    const ws = toLevel(wsLevel);
    if (ws === null) return CONSOLE_ACCESS.UNKNOWN;
    if (WORKSPACE_GRANTS.has(ws)) return CONSOLE_ACCESS.ALLOWED;
    return ws === LEVEL.OPERATOR
      ? CONSOLE_ACCESS.OPERATOR
      : CONSOLE_ACCESS.VIEWER;
  }
  if (org === LEVEL.OPERATOR) {
    // Without a workspace role yet, the organization role names the person.
    const ws = toLevel(wsLevel);
    return ws === null || ws === LEVEL.OPERATOR || WORKSPACE_GRANTS.has(ws)
      ? CONSOLE_ACCESS.OPERATOR
      : CONSOLE_ACCESS.VIEWER;
  }
  return CONSOLE_ACCESS.VIEWER;
}

// Workspaces that turned this user away, and as what, this tab only.
const refused = new Map();
const listeners = new Set();
let version = 0;
const notify = () => {
  version += 1;
  listeners.forEach((listener) => listener());
};
const keyOf = (workspaceId) => String(workspaceId ?? "");

export function rememberViewerRefusal(
  workspaceId,
  access = CONSOLE_ACCESS.VIEWER,
) {
  const key = keyOf(workspaceId);
  if (refused.get(key) === access) return;
  refused.set(key, access);
  notify();
}

export function forgetViewerRefusal(workspaceId) {
  if (refused.delete(keyOf(workspaceId))) notify();
}

export function resetConsoleAccessForTests() {
  refused.clear();
  notify();
}

const subscribe = (listener) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};
const snapshot = () => version;

/**
 * @returns {{ access: string, refusedByExchange: boolean, workspaceId: string | null }}
 */
export function useConsoleAccess() {
  const { orgLevel } = useOrganization();
  const { wsLevel, currentWorkspaceId, currentWorkspaceRole } = useWorkspace();
  useSyncExternalStore(subscribe, snapshot, snapshot);
  const refusedByExchange = refused.has(keyOf(currentWorkspaceId));
  return {
    access: refusedByExchange
      ? refused.get(keyOf(currentWorkspaceId))
      : consoleAccessFor(
          orgLevel,
          SEAT_LEVELS.get(currentWorkspaceRole) ?? wsLevel,
        ),
    refusedByExchange,
    workspaceId: currentWorkspaceId ?? null,
  };
}
