import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { fireEvent, render } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { DASHBOARD_KEYS, useReorderWidgets } from "src/hooks/useDashboards";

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
      queryKey: DASHBOARD_KEYS.detail("dash-1"),
    });
  });
});

describe("DashboardDetailView width resize isolation", () => {
  it("patches only the two resized widgets without calling reorder", async () => {
    vi.resetModules();

    const updateWidgetMutate = vi.fn();
    const reorderWidgetsMutate = vi.fn();

    vi.doMock("src/hooks/useDashboards", () => ({
      useDashboardDetail: () => ({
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
      }),
      useUpdateDashboard: () => ({ mutate: vi.fn() }),
      useUpdateWidget: () => ({ mutate: updateWidgetMutate }),
      useDeleteWidget: () => ({ mutate: vi.fn(), isPending: false }),
      useDeleteDashboard: () => ({ mutate: vi.fn(), isPending: false }),
      useExportDashboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
      useReorderWidgets: () => ({ mutate: reorderWidgetsMutate }),
      useDuplicateWidget: () => ({ mutate: vi.fn() }),
      useCreateWidget: () => ({ mutateAsync: vi.fn() }),
    }));

    vi.doMock("react-router-dom", async (orig) => ({
      ...(await orig()),
      useParams: () => ({ dashboardId: "dash-1" }),
      useNavigate: () => vi.fn(),
    }));

    vi.doMock("src/sections/dashboards/useCanEditDashboard", () => ({
      default: () => ({
        canCreate: true,
        canUpdate: true,
        canDelete: true,
        isReadOnly: false,
      }),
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
