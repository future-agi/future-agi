// The Console's workspace switcher, host side (see embed/host-workspaces.js
// for the messages). The Console asks for the person's workspaces and, when
// they pick one, for the switch. This page lists the same workspaces Future
// AGI's own switcher does, performs that same switch (WorkspaceContext's
// switchWorkspace, so the same server-side permission checks) and lands the
// page on the Console route that was in view; the reload brings the frame
// back under the new workspace.
//
// Like every other child message, a request counts only when it comes from
// the frame's own window AND from its expected origin, and this page answers
// only once the frame holds its key (the gate said ready). The Console asks
// for the list and the account right after its gate says ready, so an ask
// can arrive before this page has marked the frame connected: an ask that
// passes every check then is remembered and answered once the frame is
// connected (one answer per kind, however many asks came). A switch is an
// action and is never remembered: one sent before the key is dropped.
// Nothing is kept in the frame.
import { useEffect, useRef } from "react";

import { fetchAllWorkspaces } from "src/api/workspaces/list";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  WORKSPACE_MESSAGE,
  WORKSPACE_REFUSAL,
  readWorkspaceSwitch,
  readWorkspacesRequest,
  workspaceSwitchResultMessage,
  workspacesMessage,
} from "src/sections/omega/embed/host-workspaces";

import {
  accountMessage,
  ACCOUNT_MESSAGE,
  readAccountRequest,
} from "src/sections/omega/embed/host-account";

import { CONSOLE_BASE_PATH } from "./console-config";

const FRAME_SELECTOR = '[data-testid="omega-embed-frame"]';
// An organization owner or admin holds that role in every workspace. The
// server's list calls both "Workspace Admin".
const ORG_WIDE_ROLES = new Set(["Owner", "Admin"]);
const LISTED_ORG_WIDE = new Set(["", "workspace_admin", "owner", "admin"]);
// The list's own word for a role ("Workspace Member"), written as the workspace
// context writes it ("workspace_member").
const listedRole = (workspace) =>
  typeof workspace.user_ws_role === "string"
    ? workspace.user_ws_role.trim().toLowerCase().replace(/\s+/g, "_")
    : "";
const FORBIDDEN_STATUS = new Set([403, 404]);

// Where the page lands: the Console route in view, or the Console home.
const consoleHref = (path) =>
  path === "/" ? CONSOLE_BASE_PATH : `${CONSOLE_BASE_PATH}${path}`;

/**
 * @param {object} options
 * @param {{ current: HTMLElement | null }} options.containerRef  wraps the frame
 * @param {string | null} options.expectedOrigin  the only origin the frame may speak from
 * @param {boolean} options.enabled  true once the frame holds its key
 * @param {Window} [options.hostWindow]
 */
export function useHostWorkspaceMessages({
  containerRef,
  expectedOrigin,
  enabled,
  hostWindow = window,
}) {
  const { currentOrganizationRole } = useOrganization();
  const { user } = useSafeAuthContext();
  const { currentWorkspaceId, currentWorkspaceRole, switchWorkspace } =
    useWorkspace();
  const latest = useRef({});
  latest.current = {
    enabled,
    user,
    currentOrganizationRole,
    currentWorkspaceId,
    currentWorkspaceRole,
    switchWorkspace,
  };
  const switching = useRef(false);
  // Asks that passed every check before the frame was connected, answered
  // by answerHeld once it is.
  const held = useRef({ list: false, account: false });
  const answerHeld = useRef(null);

  useEffect(() => {
    if (!expectedOrigin) return undefined;
    held.current = { list: false, account: false };
    const frameWindow = () =>
      containerRef.current?.querySelector(FRAME_SELECTOR)?.contentWindow ??
      null;
    const reply = (message) =>
      frameWindow()?.postMessage(message, expectedOrigin);
    const refuse = (reason) => reply(workspaceSwitchResultMessage(reason));

    // The role the person holds in a workspace, from the server's list, which
    // is read again for every answer: a role that changed since this page
    // loaded shows. An organization owner or admin reads as that while the
    // list agrees, and what the page remembers fills in for a list without a
    // role.
    const roleIn = (workspace, current) => {
      const { currentWorkspaceRole, currentOrganizationRole } = latest.current;
      const listed = listedRole(workspace);
      if (
        ORG_WIDE_ROLES.has(currentOrganizationRole) &&
        LISTED_ORG_WIDE.has(listed)
      )
        return currentOrganizationRole;
      return listed || (current && currentWorkspaceRole) || "";
    };

    const answerList = async () => {
      let list;
      try {
        list = await fetchAllWorkspaces();
      } catch {
        return;
      }
      const currentId = latest.current.currentWorkspaceId;
      const items = list.map((workspace) => {
        const current = workspace.id === currentId;
        return {
          id: workspace.id,
          name: workspace.display_name?.trim() || workspace.name,
          role: roleIn(workspace, current),
          current,
        };
      });
      // The Console shows exactly one current workspace; with none there is
      // nothing true to send. A row that came twice (a workspace was added
      // while the list was read) is sent once.
      if (!items.some((item) => item.current)) return;
      reply(workspacesMessage(items));
    };

    const performSwitch = async ({ workspaceId, path }) => {
      if (switching.current) return;
      switching.current = true;
      try {
        let list;
        try {
          list = await fetchAllWorkspaces();
        } catch {
          refuse(WORKSPACE_REFUSAL.unavailable);
          return;
        }
        if (!list.some((workspace) => workspace.id === workspaceId)) {
          refuse(WORKSPACE_REFUSAL.notAllowed);
          return;
        }
        const { currentWorkspaceId: from, switchWorkspace: doSwitch } =
          latest.current;
        const redirectTo = consoleHref(path);
        if (workspaceId === from) {
          // Already here: no switch to make, only the route to land on.
          hostWindow.location.assign(redirectTo);
          return;
        }
        try {
          await doSwitch(workspaceId, from, { redirectTo });
        } catch (error) {
          refuse(
            FORBIDDEN_STATUS.has(error?.statusCode)
              ? WORKSPACE_REFUSAL.notAllowed
              : WORKSPACE_REFUSAL.unavailable,
          );
        }
      } finally {
        switching.current = false;
      }
    };

    // The Console's Account section: the signed-in person's name and email,
    // display only. Nobody signed in, nothing to say.
    const answerAccount = () => {
      if (latest.current.user) reply(accountMessage(latest.current.user));
    };

    const onMessage = (event) => {
      const data = event.data;
      if (!data || typeof data !== "object") return;
      if (
        data.type !== WORKSPACE_MESSAGE.request &&
        data.type !== WORKSPACE_MESSAGE.switch &&
        data.type !== ACCOUNT_MESSAGE.request
      )
        return;
      if (event.origin !== expectedOrigin) return;
      const target = frameWindow();
      if (!target || event.source !== target) return;
      const connected = latest.current.enabled;
      if (data.type === ACCOUNT_MESSAGE.request) {
        if (!readAccountRequest(data)) return;
        if (connected) answerAccount();
        else held.current.account = true;
        return;
      }
      if (data.type === WORKSPACE_MESSAGE.request) {
        if (!readWorkspacesRequest(data)) return;
        if (connected) answerList();
        else held.current.list = true;
        return;
      }
      if (!connected) return;
      const request = readWorkspaceSwitch(data);
      if (request) performSwitch(request);
    };
    answerHeld.current = () => {
      const { list, account } = held.current;
      held.current = { list: false, account: false };
      if (account) answerAccount();
      if (list) answerList();
    };
    hostWindow.addEventListener("message", onMessage);
    return () => {
      hostWindow.removeEventListener("message", onMessage);
      answerHeld.current = null;
      held.current = { list: false, account: false };
    };
  }, [containerRef, expectedOrigin, hostWindow]);

  // The frame is connected: answer what it asked for before.
  useEffect(() => {
    if (enabled) answerHeld.current?.();
  }, [enabled]);
}
