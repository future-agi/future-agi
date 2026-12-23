import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import WorkspaceGeneral from "../WorkspaceGeneral";

// The server's shared links take no dataset (tracer/serializers/
// shared_link.py, SUPPORTED_SHARED_RESOURCE_TYPE_CHOICES), so General must not
// offer a working switch for public dataset links.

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
    currentWorkspaceId: "ws-1",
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
  it("shows public dataset links as not in this release and asks the server nothing", () => {
    render(
      <HelmetProvider>
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter>
            <WorkspaceGeneral />
          </MemoryRouter>
        </QueryClientProvider>
      </HelmetProvider>,
    );
    const sharing = within(screen.getByTestId("workspace-sharing-card"));
    expect(sharing.getByText(NOT_IN_RELEASE)).toBeVisible();
    expect(
      sharing.getByRole("checkbox", { name: "Public links" }),
    ).toBeDisabled();
    expect(h.get).not.toHaveBeenCalled();
    expect(h.put).not.toHaveBeenCalled();
  });
});
