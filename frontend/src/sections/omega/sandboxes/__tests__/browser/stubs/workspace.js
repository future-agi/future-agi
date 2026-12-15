// The selected workspace, as WorkspaceContext gives it in the app.
import { useSyncExternalStore } from "react";
export * from "/src/contexts/WorkspaceContext.jsx";

let workspace = {
  currentWorkspaceId: "ws-a",
  currentWorkspaceDisplayName: "Acme Labs",
  currentWorkspaceName: "acme-labs",
};

const listeners = new Set();
const subscribe = (listener) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};
const snapshot = () => workspace;
window.__sbxSetWorkspace = (patch) => {
  workspace = { ...workspace, ...patch };
  listeners.forEach((listener) => listener());
};
export const useWorkspace = () => useSyncExternalStore(subscribe, snapshot);
