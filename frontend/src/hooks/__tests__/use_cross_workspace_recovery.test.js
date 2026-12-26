import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";

const mocks = vi.hoisted(() => ({
  switchWorkspace: vi.fn(),
  refetch: vi.fn(),
  resolved: null,
  isFetching: false,
  resolveError: null,
  currentWorkspaceId: "ws-current",
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    switchWorkspace: mocks.switchWorkspace,
    currentWorkspaceId: mocks.currentWorkspaceId,
  }),
}));

vi.mock("src/hooks/useDashboards", () => ({
  useResolveDashboardWorkspace: () => ({
    data: mocks.resolved,
    isFetching: mocks.isFetching,
    error: mocks.resolveError,
    refetch: mocks.refetch,
  }),
}));

import { useCrossWorkspaceRecovery } from "src/hooks/use_cross_workspace_recovery";

const FOUR_OH_FOUR = { statusCode: 404 };
const DASHBOARD_PATH = "/dashboard/dashboards/dash-1?range=7d#widget-2";

function renderRecovery(error = FOUR_OH_FOUR) {
  return renderHook(() =>
    useCrossWorkspaceRecovery({
      dashboardId: "dash-1",
      isError: Boolean(error),
      error,
      isLoading: false,
    }),
  );
}

describe("useCrossWorkspaceRecovery", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.resolved = null;
    mocks.isFetching = false;
    mocks.resolveError = null;
    mocks.currentWorkspaceId = "ws-current";
    mocks.switchWorkspace.mockResolvedValue(undefined);
    mocks.refetch.mockResolvedValue(undefined);
    window.history.replaceState(null, "", DASHBOARD_PATH);
  });

  it("does not resolve when the dashboard failed for a non-404 reason", () => {
    renderRecovery({ statusCode: 500 });

    expect(mocks.refetch).not.toHaveBeenCalled();
    expect(mocks.switchWorkspace).not.toHaveBeenCalled();
  });

  it("resolves once on a 404 and switches to the workspace it finds, landing back on this page", async () => {
    const { rerender } = renderRecovery();

    expect(mocks.refetch).toHaveBeenCalledTimes(1);

    mocks.resolved = { workspace_id: "ws-other", workspace_name: "Other" };
    rerender();

    await waitFor(() => expect(mocks.switchWorkspace).toHaveBeenCalledTimes(1));
    expect(mocks.switchWorkspace).toHaveBeenCalledWith(
      "ws-other",
      "ws-current",
      DASHBOARD_PATH,
    );
  });

  it("does not switch when the resolved workspace is the current one", async () => {
    mocks.resolved = { workspace_id: "ws-current", workspace_name: "Current" };
    renderRecovery();

    await waitFor(() => expect(mocks.refetch).toHaveBeenCalledTimes(1));
    expect(mocks.switchWorkspace).not.toHaveBeenCalled();
  });

  it("resolves again and then switches when retryResolve runs after a failed lookup", async () => {
    mocks.resolveError = { statusCode: 503 };
    const { result, rerender } = renderRecovery();

    expect(mocks.refetch).toHaveBeenCalledTimes(1);

    // The lookup failed; a user-initiated retry has to run it again.
    act(() => {
      result.current.retryResolve();
    });
    rerender();

    await waitFor(() => expect(mocks.refetch).toHaveBeenCalledTimes(2));

    mocks.resolveError = null;
    mocks.resolved = { workspace_id: "ws-other", workspace_name: "Other" };
    rerender();

    await waitFor(() => expect(mocks.switchWorkspace).toHaveBeenCalledTimes(1));
    expect(mocks.switchWorkspace).toHaveBeenCalledWith(
      "ws-other",
      "ws-current",
      DASHBOARD_PATH,
    );
  });

  it("surfaces a failed switch and does not retry it in a loop", async () => {
    mocks.switchWorkspace.mockRejectedValue(new Error("switch failed"));
    mocks.resolved = { workspace_id: "ws-other", workspace_name: "Other" };

    const { result } = renderRecovery();

    await waitFor(() => expect(result.current.switchError).toBeTruthy());
    expect(result.current.isSwitching).toBe(false);
    expect(mocks.switchWorkspace).toHaveBeenCalledTimes(1);
  });

  it("retries a failed switch when retryResolve runs", async () => {
    mocks.switchWorkspace
      .mockRejectedValueOnce(new Error("switch failed"))
      .mockResolvedValueOnce(undefined);
    mocks.resolved = { workspace_id: "ws-other", workspace_name: "Other" };

    const { result } = renderRecovery();

    await waitFor(() => expect(result.current.switchError).toBeTruthy());

    act(() => {
      result.current.retryResolve();
    });

    await waitFor(() => expect(mocks.switchWorkspace).toHaveBeenCalledTimes(2));
    expect(result.current.switchError).toBeNull();
  });
});
