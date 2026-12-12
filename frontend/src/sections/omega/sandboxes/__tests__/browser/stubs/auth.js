// Mock the session, not authorization. The aliased hooks and any relative
// hook imports used by the real guards read the same production context.
import { useSyncExternalStore } from "react";

export * from "/src/auth/hooks/use-auth-context.js";

const listeners = new Set();
let viewer = {};
export const readHarnessViewer = () => viewer;
window.__sbxSetViewer = (patch) => {
  viewer = { ...viewer, ...patch };
  listeners.forEach((listener) => listener());
};

const subscribe = (listener) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};

export function useHarnessAuth() {
  const flags = useSyncExternalStore(subscribe, readHarnessViewer);
  const isAdmin = flags.role === "admin";
  return {
    ...flags,
    authenticated: true,
    loading: false,
    method: "jwt",
    user: {
      id: "harness-user",
      email: "harness@example.invalid",
      organization_role: isAdmin ? "Owner" : "Member",
      // Updates checks numeric org level ahead of the role string. An
      // override never grants Updates to a non-admin.
      org_level:
        typeof flags.canOpenUpdates === "boolean"
          ? flags.canOpenUpdates && isAdmin
            ? 8
            : 1
          : undefined,
    },
    role:
      flags.role === "workspace-admin"
        ? "workspace_admin"
        : flags.role === "member"
          ? "workspace_member"
          : null,
  };
}
