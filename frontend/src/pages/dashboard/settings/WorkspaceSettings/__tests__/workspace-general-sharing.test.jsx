import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import WorkspaceGeneral from "../WorkspaceGeneral";

// The policy governs public dataset links, which the server makes and opens
// (model_hub/services/dataset_public_link.py).

const h = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));

vi.mock("src/api/workspaces/list", () => ({
  workspacesListKey: ["workspaces-list"],
  useWorkspaceFromList: () => ({
    workspace: { id: "ws-1", display_name: "Design", user_ws_level: 8 },
    isLoading: false,
    isError: false,
  }),
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ workspaceId: "ws-1" }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-2",
    updateWorkspaceName: vi.fn(),
  }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => null,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: h.get, put: h.put },
  endpoints: {
    workspace: {
      workspaceList: "/workspaces/",
      workspaceUpdate: (id) => `/workspaces/${id}/`,
    },
    develop: {
      workspaceSharingPolicy: (id) =>
        `/model-hub/workspaces/${id}/sharing-policy/`,
      auditLog: "/model-hub/audit/",
    },
  },
}));

afterEach(cleanup);

describe("Workspace settings, General: Sharing", () => {
  it("reads the workspace's policy and turns public links on", async () => {
    // policy_view (futureagi/model_hub/services/dataset_share.py).
    const policy = {
      workspace_id: "ws-1",
      workspace_name: "Design",
      public_links: false,
      max_days: 30,
      max_days_limit: 30,
      expiry_choices: [1, 7, 30],
      default_expiry_days: 7,
      can_edit: true,
      updated_by: null,
      updated_at: null,
      active_links: 0,
    };
    h.get.mockResolvedValue({ data: policy });
    h.put.mockResolvedValue({ data: { ...policy, public_links: true } });
    render(
      <HelmetProvider>
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter>
            <WorkspaceGeneral />
          </MemoryRouter>
        </QueryClientProvider>
      </HelmetProvider>,
    );
    const url = "/model-hub/workspaces/ws-1/sharing-policy/";
    const sharing = within(await screen.findByTestId("workspace-sharing-card"));
    // Another workspace is the current one, so the request names this one.
    const inWorkspace = { headers: { "X-Workspace-Id": "ws-1" } };
    expect(h.get).toHaveBeenCalledWith(url, inWorkspace);
    expect(sharing.queryByText(NOT_IN_RELEASE)).toBeNull();
    const publicLinks = sharing.getByRole("checkbox", { name: "Public links" });
    expect(publicLinks).not.toBeChecked();
    fireEvent.click(publicLinks);
    await waitFor(() =>
      expect(h.put).toHaveBeenCalledExactlyOnceWith(
        url,
        { public_links: true },
        inWorkspace,
      ),
    );
    await waitFor(() => expect(publicLinks).toBeChecked());
  });
});
