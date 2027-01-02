// The tables that read their own rows are read again after Falcon's change.
import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { act, render, waitFor } from "src/utils/test-utils";
import UserManagementV2 from "src/pages/dashboard/settings/UserManagementV2/UserManagementV2";
import DatasetOptimizationRunList from "src/sections/develop-detail/DatasetOptimization/DatasetOptimizationRunList";
import DevKeysView from "src/sections/keys/view/dev-keys-view";
import {
  announceToolDone,
  useRefreshShownData,
} from "../helpers/falconChanges";

const h = vi.hoisted(() => ({ refresh: vi.fn(), get: vi.fn() }));

vi.mock("ag-grid-react", async () => {
  const { forwardRef, useImperativeHandle } = await import("react");
  return {
    AgGridReact: forwardRef(function Grid(_props, ref) {
      useImperativeHandle(ref, () => ({
        api: {
          refreshServerSide: h.refresh,
          setGridOption: vi.fn(),
          collapseAll: vi.fn(),
        },
      }));
      return <div data-testid="grid" />;
    }),
  };
});
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: h.get, post: vi.fn(), defaults: { headers: {} } },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner", user: { id: "u1" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
}));
vi.mock("src/pages/dashboard/settings/UserManagementV2/AllActionForm", () => ({
  default: () => null,
}));
vi.mock("src/pages/dashboard/settings/UserManagementV2/UserHeaders", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The real one draws only the rows that fit on the screen, here none.
vi.mock("src/components/data-table/DataTable", () => {
  const DataTable = ({ columns, data }) =>
    data.map((row) =>
      columns
        .filter((column) => column.id === "key_name")
        .map((column) => (
          <div key={row.id}>
            {column.cell({
              getValue: () => row.key_name,
              row: { original: row },
            })}
          </div>
        )),
    );
  return { default: DataTable };
});

beforeEach(() => {
  h.get.mockReset().mockResolvedValue({
    data: { result: { metadata: { total_rows: 1 }, table: [] } },
  });
});

it.each([
  ["members", <UserManagementV2 key="p" />, "invite_users"],
  [
    "optimization runs",
    <DatasetOptimizationRunList key="p" datasetId="ds-1" />,
    "create_optimization_run",
  ],
])("the table of %s", async (_name, page, tool) => {
  const view = render(page);
  expect(await view.findByTestId("grid")).toBeInTheDocument();
  h.refresh.mockClear();

  act(() => announceToolDone(tool));
  await waitFor(() => expect(h.refresh).toHaveBeenCalledTimes(1), {
    timeout: 3000,
  });
});

it("the page of API keys", async () => {
  const answer = (enabled) =>
    h.get.mockResolvedValue({
      data: {
        status: true,
        result: {
          metadata: { total_rows: 1, total_pages: 1 },
          table: [{ id: "k1", key_name: "Build key", enabled, type: "user" }],
        },
      },
    });
  const Layout = () => {
    useRefreshShownData();
    return null;
  };
  answer(true);
  const view = render(
    <>
      <Layout />
      <DevKeysView />
    </>,
  );
  expect(await view.findByText("Active")).toBeInTheDocument();

  answer(false);
  act(() => announceToolDone("revoke_api_key"));
  expect(
    await view.findByText("Disabled", {}, { timeout: 3000 }),
  ).toBeInTheDocument();
});
