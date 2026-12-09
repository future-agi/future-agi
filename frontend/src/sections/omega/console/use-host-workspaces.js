// The Console's workspace switcher, host side (see embed/host-workspaces.js
// for the messages). The Console asks for the person's workspaces and, when
// they pick one, for the switch. This page lists the same workspaces Future
// AGI's own switcher does, performs that same switch (WorkspaceContext's
// switchWorkspace, so the same server-side permission checks) and lands the
// page on the Console route that was in view; the reload brings the frame
// back under the new workspace.
//
// Like every other child message, a request counts only when it comes from
// the frame's own window AND from its expected origin, and only once the
// frame holds its key (the gate said ready). Nothing is kept in the frame.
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
// An organization owner or admin holds that role in every workspace.
const ORG_WIDE_ROLES = new Set(["Owner", "Admin"]);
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

  useEffect(() => {
    if (!expectedOrigin) return undefined;
    const frameWindow = () =>
      containerRef.current?.querySelector(FRAME_SELECTOR)?.contentWindow ??
      null;
    const reply = (message) =>
      frameWindow()?.postMessage(message, expectedOrigin);
    const refuse = (reason) => reply(workspaceSwitchResultMessage(reason));

    // The role the person holds in a workspace, as far as this page knows it:
    // the current one's from the workspace context, an organization owner's or
    // admin's everywhere, and otherwise not known here (an empty string).
    const roleIn = (current) => {
      if (current) return latest.current.currentWorkspaceRole || "";
      const orgRole = latest.current.currentOrganizationRole;
      return ORG_WIDE_ROLES.has(orgRole) ? orgRole : "";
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
          name: workspace.display_name || workspace.name || "",
          role: roleIn(current),
          current,
        };
      });
      // The Console shows exactly one current workspace; with none (or a list
      // that cannot be told) there is nothing true to send.
      if (items.filter((item) => item.current).length !== 1) return;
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

    const onMessage = (event) => {
      if (!latest.current.enabled) return;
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
      if (data.type === ACCOUNT_MESSAGE.request) {
        // The Console's Account section: the signed-in person's name and
        // email, display only. Nobody signed in, nothing to say.
        if (readAccountRequest(data) && latest.current.user)
          reply(accountMessage(latest.current.user));
        return;
      }
      if (data.type === WORKSPACE_MESSAGE.request) {
        if (readWorkspacesRequest(data)) answerList();
        return;
      }
      const request = readWorkspaceSwitch(data);
      if (request) performSwitch(request);
    };
    hostWindow.addEventListener("message", onMessage);
    return () => hostWindow.removeEventListener("message", onMessage);
  }, [containerRef, expectedOrigin, hostWindow]);
}
