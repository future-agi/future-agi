import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";

import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import UserManagementV2 from "../UserManagementV2";

const mocks = vi.hoisted(() => ({ grid: vi.fn(), get: vi.fn() }));

vi.mock("../GridTable", () => ({
  default: React.forwardRef(function GridTable(props, _ref) {
    mocks.grid(props);
    return null;
  }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    rbac: {
      memberList: "/accounts/organization/members/",
      workspaceMemberList: (id) => `/accounts/workspace/${id}/members/`,
    },
  },
}));
vi.mock("src/utils/logger", () => ({ default: { warn: vi.fn() } }));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => ({}) }));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
}));
vi.mock("../UserManagementStore", () => ({
  useUserManagementStore: () => ({ setUsersList: vi.fn() }),
}));
vi.mock("../AllActionForm", () => ({ default: () => null }));
vi.mock("../UserHeaders", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const renderGrid = (page) => {
  const client = new QueryClient();
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>{page}</QueryClientProvider>
    </HelmetProvider>,
  );
  return mocks.grid.mock.lastCall[0];
};

const orgRoleColumn = (grid) =>
  grid.columnDefs.find(({ colId }) => colId === "org_level");

describe("UserManagementV2 Organisation Role sorting", () => {
  beforeEach(() => vi.clearAllMocks());

  it("disables sorting in workspace scope", () => {
    const grid = renderGrid(<UserManagementV2 workspaceScope />);
    expect(orgRoleColumn(grid).sortable).toBe(false);
  });

  it("keeps sorting enabled in organisation scope", () => {
    const grid = renderGrid(<UserManagementV2 />);
    expect(orgRoleColumn(grid).sortable).not.toBe(false);
  });

  it("requests the default sort for a workspace org_level sort", async () => {
    mocks.get.mockResolvedValueOnce({ data: { results: [], total: 0 } });
    const grid = renderGrid(<UserManagementV2 workspaceScope />);
    const api = { setGridOption: vi.fn() };
    grid.onGridReady({ api });
    const [, datasource] = api.setGridOption.mock.calls.find(
      ([option]) => option === "serverSideDatasource",
    );
    const success = vi.fn();
    await datasource.getRows({
      request: {
        startRow: 0,
        sortModel: [{ colId: "org_level", sort: "asc" }],
      },
      api,
      success,
      fail: vi.fn(),
    });

    expect(mocks.get).toHaveBeenCalledWith(
      "/accounts/workspace/ws-1/members/",
      expect.objectContaining({
        params: expect.objectContaining({ sort: "-created_at" }),
      }),
    );
    expect(success).toHaveBeenCalledWith({ rowData: [], rowCount: 0 });
  });

  it("declares minWidth on every column so narrow viewports scroll instead of crushing cells", () => {
    const grid = renderGrid(<UserManagementV2 />);
    expect(grid.columnDefs.length).toBeGreaterThanOrEqual(6);
    for (const col of grid.columnDefs) {
      expect(col.minWidth).toBeGreaterThanOrEqual(56);
    }
  });
});

describe("UserManagementV2 load failure error state", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockReset();
  });

  const renderNoRetry = (page) => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <HelmetProvider>
        <QueryClientProvider client={client}>{page}</QueryClientProvider>
      </HelmetProvider>,
    );
    return mocks.grid.mock.lastCall[0];
  };

  it.each([
    ["organization members", <UserManagementV2 key="org" />],
    ["workspace members", <UserManagementV2 key="ws" workspaceScope />],
  ])("shows error state with retry when %s fails", async (_, page) => {
    mocks.get
      .mockRejectedValueOnce({ response: { status: 500 } })
      .mockResolvedValueOnce({ data: { results: [], total: 0 } });

    const grid = renderNoRetry(page);
    const api = {
      setGridOption: vi.fn(),
      showLoadingOverlay: vi.fn(),
    };
    grid.onGridReady({ api });
    const [, datasource] = api.setGridOption.mock.calls.find(
      ([option]) => option === "serverSideDatasource",
    );
    const fail = vi.fn();

    await act(async () => {
      await datasource.getRows({
        request: { startRow: 0, sortModel: [] },
        api,
        success: vi.fn(),
        fail,
      });
    });

    expect(fail).toHaveBeenCalledTimes(1);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /couldn't load members/i,
    );
    expect(api.showLoadingOverlay).not.toHaveBeenCalled();

    const gridsBeforeRetry = mocks.grid.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: /try again/i }));

    await waitFor(() =>
      expect(mocks.grid.mock.calls.length).toBeGreaterThan(gridsBeforeRetry),
    );
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("still resolves AG Grid callback when a load is superseded", async () => {
    let resolveFirst;
    mocks.get.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
    );

    const grid = renderNoRetry(<UserManagementV2 />);
    const api = { setGridOption: vi.fn(), showLoadingOverlay: vi.fn() };
    grid.onGridReady({ api });
    const [, firstDs] = api.setGridOption.mock.calls.find(
      ([option]) => option === "serverSideDatasource",
    );
    const success = vi.fn();
    const pendingLoad = firstDs.getRows({
      request: { startRow: 0, sortModel: [] },
      api,
      success,
      fail: vi.fn(),
    });

    // Supersede the first datasource before its request settles.
    grid.onGridReady({ api });
    api.setGridOption.mockClear();

    await act(async () => {
      resolveFirst({ data: { results: [{ id: "u1" }], total: 1 } });
      await pendingLoad;
    });

    expect(success).toHaveBeenCalledWith({
      rowData: [{ id: "u1" }],
      rowCount: 1,
    });
    expect(api.setGridOption).not.toHaveBeenCalledWith(
      "context",
      expect.anything(),
    );
  });
});
