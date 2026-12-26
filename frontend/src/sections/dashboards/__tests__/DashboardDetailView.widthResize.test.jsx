import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { fireEvent, render } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { useReorderWidgets } from "src/hooks/useDashboards";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      post: vi.fn(),
    },
  };
});

describe("useReorderWidgets optimistic concurrency", () => {
  beforeEach(() => {
    axios.post.mockReset();
  });

  it("sends expected_updated_at and invalidates dashboard detail on 409 conflict", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    axios.post.mockRejectedValueOnce({ response: { status: 409 } });

    const wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => useReorderWidgets(), { wrapper });

    await act(async () => {
      try {
        await result.current.mutateAsync({
          dashboardId: "dash-1",
          order: [{ id: "w-1", width: 5 }],
          expectedUpdatedAt: "2026-12-23T10:00:00.000000Z",
        });
      } catch {
        // Expected 409 rejection
      }
    });

    expect(axios.post).toHaveBeenCalledWith(
      endpoints.dashboard.widgetReorder("dash-1"),
      {
        order: [{ id: "w-1", width: 5 }],
        expected_updated_at: "2026-12-23T10:00:00.000000Z",
      },
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["dashboards", "detail", "dash-1"],
    });
  });
});

describe("DashboardDetailView width resize isolation", () => {
  it("patches only the two resized widgets without calling reorder", async () => {
    vi.resetModules();

    const updateWidgetMutate = vi.fn();
    const reorderWidgetsMutate = vi.fn();

    const detailResult = {
      data: {
        id: "dash-1",
        name: "Layout Test",
        updated_at: "2026-12-23T10:00:00.000000Z",
        widgets: [
          { id: "w-a", name: "Widget A", position: 0, width: 6, height: 4 },
          { id: "w-b", name: "Widget B", position: 1, width: 6, height: 4 },
          { id: "w-c", name: "Widget C", position: 2, width: 12, height: 4 },
        ],
      },
      isLoading: false,
      isError: false,
      error: null,
      refetch: vi.fn(),
    };
    const resolveWorkspaceResult = {
      data: null,
      isFetching: false,
      error: null,
      refetch: vi.fn(),
    };
    const updateDashboardMutation = { mutate: vi.fn() };
    const updateWidgetMutation = { mutate: updateWidgetMutate };
    const deleteWidgetMutation = { mutate: vi.fn(), isPending: false };
    const deleteDashboardMutation = { mutate: vi.fn(), isPending: false };
    const exportDashboardMutation = { mutateAsync: vi.fn(), isPending: false };
    const reorderWidgetsMutation = { mutate: reorderWidgetsMutate };
    const duplicateWidgetMutation = { mutate: vi.fn() };
    const createWidgetMutation = { mutateAsync: vi.fn() };
    const editPerms = {
      canCreate: true,
      canUpdate: true,
      canDelete: true,
      isReadOnly: false,
    };
    const routeParams = { dashboardId: "dash-1" };
    const navigateFn = vi.fn();

    vi.doMock("src/hooks/useDashboards", async (importOriginal) => {
      const actual = await importOriginal();
      return {
        ...actual,
        useDashboardDetail: () => detailResult,
        useResolveDashboardWorkspace: () => resolveWorkspaceResult,
        useUpdateDashboard: () => updateDashboardMutation,
        useUpdateWidget: () => updateWidgetMutation,
        useDeleteWidget: () => deleteWidgetMutation,
        useDeleteDashboard: () => deleteDashboardMutation,
        useExportDashboard: () => exportDashboardMutation,
        useReorderWidgets: () => reorderWidgetsMutation,
        useDuplicateWidget: () => duplicateWidgetMutation,
        useCreateWidget: () => createWidgetMutation,
      };
    });

    vi.doMock("react-router-dom", async (orig) => ({
      ...(await orig()),
      useParams: () => routeParams,
      useNavigate: () => navigateFn,
    }));

    vi.doMock("../hooks/useCanEditDashboard", () => ({
      default: () => editPerms,
    }));

    vi.doMock("../WidgetChart", () => ({ default: () => null }));
    vi.doMock("../TopicsWidget", () => ({ default: () => null }));
    vi.doMock("src/sections/projects/SQLQuery/SQLQueryWidget", () => ({
      default: () => null,
    }));

    const { default: DashboardDetailView } = await import(
      "../DashboardDetailView"
    );
    const { container } = render(<DashboardDetailView />);

    // Find the horizontal width resize divider right after Widget A.
    const widgetAEl = container.querySelector('[data-widget-id="w-a"]');
    expect(widgetAEl).not.toBeNull();
    const handle = widgetAEl.nextElementSibling;
    expect(handle).not.toBeNull();

    fireEvent.mouseDown(handle, { clientX: 600 });
    fireEvent.mouseMove(document, { clientX: 500 });
    fireEvent.mouseUp(document, { clientX: 500 });

    expect(reorderWidgetsMutate).not.toHaveBeenCalled();
    expect(updateWidgetMutate).toHaveBeenCalledTimes(2);
    expect(updateWidgetMutate).toHaveBeenCalledWith({
      dashboardId: "dash-1",
      widgetId: "w-a",
      data: { width: 5 },
    });
    expect(updateWidgetMutate).toHaveBeenCalledWith({
      dashboardId: "dash-1",
      widgetId: "w-b",
      data: { width: 7 },
    });
  });
});
