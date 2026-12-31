import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";

import { render } from "src/utils/test-utils";
import { OPENAPI_CONTRACT } from "src/api/contracts/openapi-contract.generated";
import { workspacesListKey } from "src/api/workspaces/list";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
  prototype: false,
}));

// The real app's create flow (L7c g1: a prototype build has no Create New
// Workspace, Share invite or row selection; see the last test).
vi.mock("src/utils/prototype", () => ({
  isPrototypeMode: () => mocks.prototype,
}));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, get: vi.fn() },
  endpoints: { workspaces: { create: "/accounts/workspaces/" } },
}));

vi.mock("notistack", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));

vi.mock("../GridTable", () => ({
  default: React.forwardRef(function GridTable() {
    return null;
  }),
}));
vi.mock("../AllActionForm", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import WorkSpaceManagement from "../WorkSpaceManagement";

const renderPage = (client = new QueryClient()) =>
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <WorkSpaceManagement />
      </QueryClientProvider>
    </HelmetProvider>,
  );

const createWorkspace = (name) => {
  fireEvent.click(screen.getByRole("button", { name: "Create New Workspace" }));
  fireEvent.change(screen.getByPlaceholderText("Enter workspace name"), {
    target: { value: name },
  });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));
};

describe("WorkSpaceManagement create workspace", () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.enqueueSnackbar.mockReset();
    mocks.prototype = false;
  });

  it("a prototype build offers no Create New Workspace (none is mocked)", () => {
    mocks.prototype = true;
    renderPage();
    expect(
      screen.queryByRole("button", { name: "Create New Workspace" }),
    ).toBeNull();
    expect(screen.queryByText("Share invite")).toBeNull();
  });

  it("sends only fields the backend create contract accepts", async () => {
    mocks.post.mockResolvedValueOnce({ data: { status: true, result: {} } });
    renderPage();

    createWorkspace("  Research  ");

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    const [url, payload] = mocks.post.mock.calls[0];
    expect(url).toBe("/accounts/workspaces/");
    expect(payload).toMatchObject({
      name: "Research",
      display_name: "Research",
    });

    // The backend rejects unknown keys with 400 "Unknown field.", so every
    // key must be declared on the WorkspaceCreateRequest serializer.
    const allowed = Object.keys(
      OPENAPI_CONTRACT.definitions.WorkspaceCreateRequest.properties,
    );
    expect(allowed.length).toBeGreaterThan(0);
    Object.keys(payload).forEach((key) => expect(allowed).toContain(key));
  });

  it("shows the server's reason once when the name is refused", async () => {
    // A 400 of WorkspaceManagementView.post as the API client passes it on.
    const refusal = {
      statusCode: 400,
      result: "Workspace name can have at most 255 characters",
    };
    mocks.post.mockRejectedValueOnce(refusal);
    // The app's own MutationCache shows the reason of a failed write.
    const shown = vi.fn();
    renderPage(
      new QueryClient({ mutationCache: new MutationCache({ onError: shown }) }),
    );

    createWorkspace("x".repeat(256));

    await waitFor(() => expect(shown).toHaveBeenCalledTimes(1));
    expect(shown.mock.calls[0][0]).toBe(refusal);
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("still says so when no answer came back", async () => {
    mocks.post.mockRejectedValueOnce(new Error("Network Error"));
    renderPage();

    createWorkspace("Research");

    await waitFor(() =>
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
        "Failed to create workspace",
        { variant: "error" },
      ),
    );
  });

  it("refreshes the workspace switcher's list once the workspace exists", async () => {
    mocks.post.mockResolvedValueOnce({ data: { status: true, result: {} } });
    const client = new QueryClient();
    // The switcher caches this list with staleTime: Infinity.
    const listKey = [...workspacesListKey, "org-1"];
    client.setQueryData(listKey, { pages: [], pageParams: [] });
    renderPage(client);

    createWorkspace("Research");

    await waitFor(() =>
      expect(client.getQueryState(listKey).isInvalidated).toBe(true),
    );
  });
});
