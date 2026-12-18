import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  endpoints: {
    develop: {
      datasetAccess: (id) => `/model-hub/datasets/${id}/access/`,
      updateDataset: (id) => `/model-hub/develops/${id}/edit_dataset_behavior/`,
    },
  },
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => h.get(...args),
    put: (...args) => h.put(...args),
    post: (...args) => h.post(...args),
  },
  get endpoints() {
    return h.endpoints;
  },
}));
vi.mock("src/routes/hooks", () => ({
  useParams: () => ({ dataset: "ds-1" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useOrgMembersInfinite: () => ({
    data: [],
    isLoading: false,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
    isFetchingNextPage: false,
  }),
}));
vi.mock("src/sections/develop/DeleteDataset/DeleteDataset", () => ({
  default: () => null,
}));

const { default: ConfigureDatasetModal } = await import(
  "src/sections/develop-detail/Common/ConfigureDatasetModal"
);
const { ACCESS_UNAVAILABLE_REASON } = await import("../accessModel");

const theme = createTheme({ palette: palette("light"), typography });

function renderModal(props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <ConfigureDatasetModal
          open
          onClose={vi.fn()}
          datasetName="Support Tickets"
          {...props}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("ConfigureDatasetModal dataset access controls", () => {
  beforeEach(() => {
    h.get.mockReset();
    h.put.mockReset();
    h.post.mockReset();
    h.endpoints = {
      develop: {
        datasetAccess: (id) => `/model-hub/datasets/${id}/access/`,
        updateDataset: (id) =>
          `/model-hub/develops/${id}/edit_dataset_behavior/`,
      },
    };
  });

  afterEach(() => cleanup());

  it("mounts AccessSection and enables Update and Delete for dataset managers", async () => {
    h.get.mockResolvedValue({
      data: {
        dataset: { id: "ds-1", name: "Support Tickets" },
        workspace: { id: "ws-1", name: "Default" },
        workspace_level: "edit",
        levels: [
          { key: "view", label: "Can view", perms: ["view"] },
          {
            key: "edit",
            label: "Can edit",
            perms: ["view", "download", "edit"],
          },
          {
            key: "manage",
            label: "Manage",
            perms: ["view", "download", "edit", "run", "manage"],
          },
        ],
        grants: [],
        requests: [],
        me: {
          level: "manage",
          perms: {
            view: true,
            download: true,
            edit: true,
            run: true,
            manage: true,
          },
          via: "owner",
        },
        can_edit: true,
        ask: [],
      },
    });
    renderModal();
    await waitFor(() =>
      expect(h.get).toHaveBeenCalledWith("/model-hub/datasets/ds-1/access/"),
    );
    expect(await screen.findByText("Access")).toBeVisible();
    expect(screen.getByRole("button", { name: "Update" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeEnabled();
  });

  it("fails closed on both Update and Delete when the access endpoint is served but unavailable", async () => {
    h.get.mockRejectedValue({ statusCode: 500, error: "Server error" });
    renderModal();
    await waitFor(() =>
      expect(h.get).toHaveBeenCalledWith("/model-hub/datasets/ds-1/access/"),
    );
    expect(
      await screen.findByText("Access controls unavailable"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Update" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(ACCESS_UNAVAILABLE_REASON).toContain("permissions");
  });

  it("keeps Update enabled and disables Delete when caller has Edit without Manage", async () => {
    h.get.mockResolvedValue({
      data: {
        dataset: { id: "ds-1", name: "Support Tickets" },
        workspace: { id: "ws-1", name: "Default" },
        workspace_level: "edit",
        levels: [
          {
            key: "edit",
            label: "Can edit",
            perms: ["view", "download", "edit"],
          },
          {
            key: "manage",
            label: "Manage",
            perms: ["view", "download", "edit", "run", "manage"],
          },
        ],
        grants: [],
        requests: [],
        me: {
          level: "edit",
          perms: {
            view: true,
            download: true,
            edit: true,
            run: false,
            manage: false,
          },
          via: "workspace",
        },
        can_edit: false,
        ask: [{ name: "Asha Rao" }],
      },
    });
    renderModal();
    await waitFor(() =>
      expect(h.get).toHaveBeenCalledWith("/model-hub/datasets/ds-1/access/"),
    );
    expect(screen.getByRole("button", { name: "Update" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
  });

  it("falls back to workspace-role open gates when the datasetAccess endpoint is absent", async () => {
    h.endpoints = {
      develop: {
        updateDataset: (id) =>
          `/model-hub/develops/${id}/edit_dataset_behavior/`,
      },
    };
    renderModal();
    expect(
      await screen.findByText("Access controls unavailable"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Update" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeEnabled();
    expect(h.get).not.toHaveBeenCalled();
  });

  it("keeps the fallback open gates when no develop endpoints are registered", async () => {
    h.endpoints = { develop: {} };
    renderModal();
    expect(
      await screen.findByText("Access controls unavailable"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Update" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeEnabled();
    expect(h.get).not.toHaveBeenCalled();
  });

  it("fails closed when the registered access endpoint rejects with a plain Error", async () => {
    h.get.mockRejectedValue(new Error("unavailable"));
    renderModal();
    expect(
      await screen.findByText("Access controls unavailable"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Update" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
  });
});
