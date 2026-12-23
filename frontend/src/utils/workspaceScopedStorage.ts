import type { StateStorage } from "zustand/middleware";
import {
  SS_KEY_WORKSPACE_ID,
  SS_KEY_WORKSPACE_ORG_ID,
} from "src/utils/sessionKeys";

interface PersistedStore {
  persist: {
    getOptions: () => { name?: string };
    rehydrate: () => Promise<void> | void;
  };
}

interface LoadedEntry {
  scope: string;
  storage: Storage;
}

// What each persisted name was last read for, and where it is kept.
const loaded = new Map<string, LoadedEntry>();
const stores = new Set<PersistedStore>();

/** The organization and workspace this tab is on, or "" while unknown. */
export function currentWorkspaceScope(): string {
  try {
    const orgId = sessionStorage.getItem(SS_KEY_WORKSPACE_ORG_ID) || "";
    const workspaceId = sessionStorage.getItem(SS_KEY_WORKSPACE_ID) || "";
    return orgId || workspaceId ? `${orgId}:${workspaceId}` : "";
  } catch {
    return "";
  }
}

const scopedKey = (name: string, scope: string) =>
  scope ? `${name}:${scope}` : name;

/**
 * Browser storage for a persisted store whose data belongs to one workspace.
 * Pass the store to `keepInWorkspace` too, so it is read again when the tab
 * moves to another workspace.
 */
export function workspaceScopedStorage(storage: Storage): StateStorage {
  return {
    getItem: (name) => {
      const scope = currentWorkspaceScope();
      loaded.set(name, { scope, storage });
      // An entry without a workspace can't be told apart from another
      // workspace's, so it is never shown in this one.
      if (scope) storage.removeItem(name);
      return storage.getItem(scopedKey(name, scope));
    },
    // The store still holds the previous workspace's data between a switch and
    // the reload that follows it; none of that may land under the new one.
    setItem: (name, value) => {
      const scope = currentWorkspaceScope();
      if (loaded.get(name)?.scope !== scope) return;
      storage.setItem(scopedKey(name, scope), value);
    },
    // Logout: the entry goes in every workspace.
    removeItem: (name) =>
      Object.keys(storage)
        .filter((key) => key === name || key.startsWith(`${name}:`))
        .forEach((key) => storage.removeItem(key)),
  };
}

export function keepInWorkspace(store: PersistedStore) {
  stores.add(store);
}

/** Read the scoped stores again if the tab is now on another workspace. */
export function loadWorkspaceStores() {
  const scope = currentWorkspaceScope();
  stores.forEach((store) => {
    const { name } = store.persist.getOptions();
    if (name && loaded.get(name)?.scope !== scope) store.persist.rehydrate();
  });
}

/** Drop what the scoped stores saved for the workspace this tab is leaving. */
export function clearWorkspaceStores() {
  const scope = currentWorkspaceScope();
  loaded.forEach(({ storage }, name) =>
    storage.removeItem(scopedKey(name, scope)),
  );
}
