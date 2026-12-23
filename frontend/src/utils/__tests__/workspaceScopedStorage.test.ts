import { beforeEach, describe, expect, it } from "vitest";
import { createJSONStorage, persist } from "zustand/middleware";
import { create, resetAllStores } from "src/utils/zustand";
import {
  clearWorkspaceStores,
  currentWorkspaceScope,
  keepInWorkspace,
  loadWorkspaceStores,
  workspaceScopedStorage,
} from "../workspaceScopedStorage";

const NAME = "scoped-test";

const goTo = (orgId: string, workspaceId: string) => {
  sessionStorage.setItem("workspaceOrgId", orgId);
  sessionStorage.setItem("workspaceId", workspaceId);
};
const leaveWorkspace = () => {
  sessionStorage.removeItem("workspaceOrgId");
  sessionStorage.removeItem("workspaceId");
};
const saved = (scope?: string) => {
  const raw = localStorage.getItem(scope ? `${NAME}:${scope}` : NAME);
  return raw ? JSON.parse(raw).state.notes : null;
};

interface Notes {
  notes: string[];
}

const makeStore = () => {
  const store = create(
    persist<Notes>(() => ({ notes: [] }), {
      name: NAME,
      storage: createJSONStorage(() => workspaceScopedStorage(localStorage)),
      merge: (stored, current) => ({
        ...current,
        notes: [],
        ...(stored as Partial<Notes> | undefined),
      }),
    }),
  );
  keepInWorkspace(store);
  return store;
};

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

describe("workspaceScopedStorage", () => {
  it("names the organization and workspace, or nothing while unknown", () => {
    expect(currentWorkspaceScope()).toBe("");
    goTo("org-a", "ws-1");
    expect(currentWorkspaceScope()).toBe("org-a:ws-1");
  });

  it("keeps each workspace's data apart, and finds it again on return", () => {
    goTo("org-a", "ws-1");
    const store = makeStore();
    store.setState({ notes: ["from ws-1"] });

    goTo("org-a", "ws-2");
    loadWorkspaceStores();
    expect(store.getState().notes).toEqual([]);
    store.setState({ notes: ["from ws-2"] });

    goTo("org-a", "ws-1");
    loadWorkspaceStores();
    expect(store.getState().notes).toEqual(["from ws-1"]);
    expect(saved("org-a:ws-2")).toEqual(["from ws-2"]);
  });

  it("saves nothing under the new workspace until the store is read again", () => {
    goTo("org-a", "ws-1");
    const store = makeStore();
    store.setState({ notes: ["from ws-1"] });

    goTo("org-b", "ws-9");
    store.setState({ notes: ["from ws-1", "written while leaving"] });

    expect(saved("org-b:ws-9")).toBeNull();
    expect(saved("org-a:ws-1")).toEqual(["from ws-1"]);
  });

  it("doesn't read again while the workspace is the same", () => {
    goTo("org-a", "ws-1");
    const store = makeStore();
    store.setState({ notes: ["open"] });
    localStorage.clear();

    loadWorkspaceStores();

    expect(store.getState().notes).toEqual(["open"]);
  });

  it("drops an entry saved before entries named their workspace", () => {
    localStorage.setItem(
      NAME,
      JSON.stringify({ state: { notes: ["whose?"] }, version: 0 }),
    );
    goTo("org-a", "ws-1");

    expect(makeStore().getState().notes).toEqual([]);
    expect(saved()).toBeNull();
  });

  it("clears only the workspace being left", () => {
    goTo("org-a", "ws-1");
    const store = makeStore();
    store.setState({ notes: ["from ws-1"] });
    localStorage.setItem(`${NAME}:org-a:ws-2`, "another tab's");

    clearWorkspaceStores();

    expect(saved("org-a:ws-1")).toBeNull();
    expect(localStorage.getItem(`${NAME}:org-a:ws-2`)).toBe("another tab's");
  });

  it("leaves nothing behind in any workspace on logout", () => {
    goTo("org-a", "ws-1");
    const store = makeStore();
    store.setState({ notes: ["from ws-1"] });
    goTo("org-a", "ws-2");
    loadWorkspaceStores();
    store.setState({ notes: ["from ws-2"] });
    localStorage.setItem(`${NAME}-other`, "not this store's");
    leaveWorkspace();

    resetAllStores();

    expect(store.getState().notes).toEqual([]);
    expect(Object.keys(localStorage)).toEqual([`${NAME}-other`]);
  });
});
