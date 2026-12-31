// @vitest-environment jsdom
/* eslint-disable react/prop-types */
// Saved views of the dataset list are kept by the server for the workspace:
// each call names the surface and no dataset, and nothing stays in the browser.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: api,
  endpoints: {
    develop: {
      r3: {
        savedViews: "/saved-views/",
        savedView: (id) => `/saved-views/${id}/`,
      },
    },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace" }),
}));
vi.mock("src/sections/common/ux/toast", () => ({
  notify: vi.fn(() => ({ undone: Promise.resolve(false) })),
}));

import { useSavedViews } from "../r3";
import { useSavedViewsModel } from "src/sections/common/ux/SavedViewsMenu";

const STATE = { q: "refund", sort: "name:asc", size: 25, f: "", group: "tag" };
// DatasetViewSerializer's answer; the database returns the keys in its order.
const VIEW = {
  id: "v1",
  surface: "datasetList",
  scope: "workspace",
  name: "Refunds",
  state: { f: "", q: "refund", size: 25, sort: "name:asc", group: "tag" },
  shared: true,
  mine: false,
  can_delete: false,
  created_by: "Asha Rao",
  created_at: "2026-12-23T10:00:00Z",
};
const page = (results, next = null) => ({
  data: { status: true, result: { results, next } },
});

let client;
const hook = (use) =>
  renderHook(use, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  setRealBackendForTests(true);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  api.get.mockResolvedValue(page([VIEW]));
  api.post.mockResolvedValue({ data: { status: true, result: VIEW } });
  api.delete.mockResolvedValue({
    data: { status: true, result: { id: "v1" } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  setRealBackendForTests(null);
});

describe("the dataset list's saved views", () => {
  it("are read from the server, every page, without a dataset", async () => {
    api.get
      .mockResolvedValueOnce(page([VIEW], "v1"))
      .mockResolvedValueOnce(page([{ ...VIEW, id: "v2", name: "Mine" }]));
    const { result } = hook(() => useSavedViews("datasetList"));
    await waitFor(() => expect(result.current.views).toHaveLength(2));
    expect(api.get.mock.calls).toEqual([
      ["/saved-views/", { params: { surface: "datasetList" } }],
      ["/saved-views/", { params: { surface: "datasetList", after: "v1" } }],
    ]);
  });

  it("are saved, shared, deleted and brought back on the server", async () => {
    const { result } = hook(() => useSavedViews("datasetList"));
    await waitFor(() => expect(result.current.views).toHaveLength(1));
    await act(() => result.current.create("Refunds", STATE, { shared: true }));
    expect(api.post).toHaveBeenLastCalledWith("/saved-views/", {
      surface: "datasetList",
      name: "Refunds",
      state: STATE,
      shared: true,
    });
    await act(() => result.current.remove("v1"));
    expect(api.delete).toHaveBeenCalledWith("/saved-views/v1/");
    await act(() => result.current.restore("v1"));
    expect(api.post).toHaveBeenLastCalledWith("/saved-views/", {
      surface: "datasetList",
      restore_id: "v1",
    });
    expect(window.localStorage).toHaveLength(0);
  });

  it("name the view that is showing whatever order its keys come back in", async () => {
    const { result } = hook(() =>
      useSavedViewsModel({ surface: "datasetList", state: STATE }),
    );
    await waitFor(() => expect(result.current.active?.name).toBe("Refunds"));
  });
});
