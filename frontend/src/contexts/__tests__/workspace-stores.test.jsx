import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";

const h = vi.hoisted(() => ({
  auth: { authenticated: false, user: null, loading: true },
  axios: { defaults: { headers: { common: {} } }, get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/utils/axios", () => ({
  default: h.axios,
  endpoints: {
    auth: { me: "/accounts/user-info/" },
    workspaces: { list: "/workspaces/", switch: "/workspaces/switch/" },
    organizations: {
      list: "/organizations/",
      switch: "/organizations/switch/",
    },
  },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => h.auth }));

import { useDesignDraftStore } from "src/sections/simulate/environments/design/useDesignDraftStore";
import { useEnvironmentsStore } from "src/sections/simulate/environments/store/useEnvironmentsStore";
import { OrganizationProvider, useOrganization } from "../OrganizationContext";
import {
  useWorkspace,
  WorkspaceProvider,
  writeSessionWorkspace,
} from "../WorkspaceContext";

const userOn = (workspaceId) => ({
  organization: { id: "org-a" },
  default_workspace_id: workspaceId,
  default_workspace_name: workspaceId,
  default_workspace_role: "workspace_admin",
});
const signIn = (workspaceId) => {
  h.auth = {
    authenticated: true,
    loading: false,
    user: userOn(workspaceId),
  };
};
const wrapper = ({ children }) => (
  <OrganizationProvider>
    <WorkspaceProvider>{children}</WorkspaceProvider>
  </OrganizationProvider>
);
const openApp = async () => {
  const app = renderHook(
    () => ({ ...useWorkspace(), ...useOrganization(), ...useReady() }),
    { wrapper },
  );
  await waitFor(() => expect(app.result.current.workspaceReady).toBe(true));
  return app;
};
const useReady = () => ({ workspaceReady: useWorkspace().isReady });

const draftNames = () =>
  Object.values(useDesignDraftStore.getState().drafts).map((d) => d.name);
const saveWork = (name) => {
  useDesignDraftStore.getState().createDesignDraft({ name });
  useEnvironmentsStore.getState().setDraft({ kind: "repo", name });
};
const savedText = () =>
  JSON.stringify([{ ...localStorage }, { ...sessionStorage }]);

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  h.axios.defaults.headers.common = {};
  h.axios.get.mockReset();
  h.axios.post.mockReset();
  sessionStorage.setItem("organizationId", "org-a");
  writeSessionWorkspace({ id: "ws-1", name: "One", orgId: "org-a" });
  // The switch ends in a hard reload; jsdom can't navigate.
  Object.defineProperty(window, "location", {
    writable: true,
    value: { assign: vi.fn(), href: "http://localhost/", pathname: "/" },
  });
  signIn("ws-1");
});

describe("unsaved environment work stays in its workspace", () => {
  it("doesn't show one workspace's drafts in the next one", async () => {
    const app = await openApp();
    act(() => saveWork("Refund desk"));

    // The server moves this tab, as when access to the workspace is lost.
    sessionStorage.removeItem("workspaceId");
    signIn("ws-2");
    app.rerender();

    await waitFor(() =>
      expect(app.result.current.currentWorkspaceId).toBe("ws-2"),
    );
    expect(draftNames()).toEqual([]);
    expect(useEnvironmentsStore.getState().draft).toBeNull();
  });

  it("clears it when the user switches workspace", async () => {
    const app = await openApp();
    act(() => saveWork("Refund desk"));
    h.axios.post.mockResolvedValue({
      data: { workspace: { id: "ws-2", name: "Two" } },
    });

    await act(() => app.result.current.switchWorkspace("ws-2", "ws-1"));
    // A write between the switch and the reload.
    act(() => saveWork("Written while leaving"));

    expect(savedText()).not.toContain("Refund desk");
    expect(savedText()).not.toContain("Written while leaving");
  });

  it("keeps it when the switch is refused", async () => {
    const app = await openApp();
    act(() => saveWork("Refund desk"));
    h.axios.post.mockRejectedValue({ message: "No access", statusCode: 403 });

    await act(async () => {
      await expect(
        app.result.current.switchWorkspace("ws-2", "ws-1"),
      ).rejects.toMatchObject({ statusCode: 403 });
    });

    expect(draftNames()).toContain("Refund desk");
    expect(savedText()).toContain("Refund desk");
  });

  it("clears it when the user switches organization", async () => {
    const app = await openApp();
    act(() => saveWork("Refund desk"));
    h.axios.post.mockResolvedValue({
      data: {
        result: {
          organization: { id: "org-b", name: "B" },
          workspace: { id: "ws-9", name: "Nine" },
        },
      },
    });

    await act(() => app.result.current.switchOrganization("org-b"));

    expect(savedText()).not.toContain("Refund desk");
  });
});
