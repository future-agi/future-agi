import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, fireEvent } from "src/utils/test-utils";
import DashboardDetailView from "../DashboardDetailView";

const h = vi.hoisted(() => ({
  createWidget: { mutateAsync: vi.fn(), isPending: false },
  reorderWidgets: { mutateAsync: vi.fn(), mutate: vi.fn(), isPending: false },
  widgets: [{ id: "w-1", name: "Tokens", position: 0, width: 12 }],
  navigate: vi.fn(),
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardDetail: () => ({
    data: { id: "dash-1", name: "My Dash", widgets: h.widgets },
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
  useUpdateDashboard: () => ({ mutate: vi.fn() }),
  useUpdateWidget: () => ({ mutate: vi.fn() }),
  useDeleteWidget: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteDashboard: () => ({ mutate: vi.fn(), isPending: false }),
  useExportDashboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useReorderWidgets: () => h.reorderWidgets,
  useDuplicateWidget: () => ({ mutate: vi.fn() }),
  useCreateWidget: () => h.createWidget,
  useResolveDashboardWorkspace: () => ({
    data: null,
    isFetching: false,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("react-router-dom", async (orig) => ({
  ...(await orig()),
  useParams: () => ({ dashboardId: "dash-1" }),
  useNavigate: () => h.navigate,
}));

vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => ({
    canCreate: true,
    canUpdate: true,
    canDelete: true,
    isReadOnly: false,
  }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));

vi.mock("../WidgetChart", () => ({
  default: () => <div data-testid="widget-chart" />,
}));

vi.mock("src/sections/projects/SQLQuery/SQLQueryWidget", () => ({
  default: () => <div data-testid="sql-query-widget" />,
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));

vi.mock("src/components/share-dialog", () => ({
  ShareDialog: () => null,
}));

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  h.createWidget = { mutateAsync: vi.fn(), isPending: false };
  h.reorderWidgets = {
    mutateAsync: vi.fn().mockResolvedValue({}),
    mutate: vi.fn(),
    isPending: false,
  };
  h.navigate.mockReset();
});

describe("DashboardDetailView add-to-row double-click guard", () => {
  it("ignores a second click while widget creation is in flight and disables the button", async () => {
    const createDeferred = deferred();
    h.createWidget.mutateAsync.mockReturnValue(createDeferred.promise);

    render(<DashboardDetailView />);

    const addBtn = screen.getByRole("button", { name: "Add widget to row" });
    expect(addBtn).toBeEnabled();

    fireEvent.click(addBtn);
    fireEvent.click(addBtn);

    expect(addBtn).toBeDisabled();
    expect(h.createWidget.mutateAsync).toHaveBeenCalledTimes(1);

    await act(async () => {
      createDeferred.resolve({ data: { result: { id: "w-new" } } });
      await createDeferred.promise;
    });

    expect(h.reorderWidgets.mutateAsync).toHaveBeenCalledTimes(1);
    expect(h.reorderWidgets.mutateAsync).toHaveBeenCalledWith({
      dashboardId: "dash-1",
      order: [
        { id: "w-1", width: 6 },
        { id: "w-new", width: 6 },
      ],
    });
    expect(addBtn).toBeEnabled();
  });

  it("disables the add-to-row button when a mutation is already pending", () => {
    h.createWidget.isPending = true;
    render(<DashboardDetailView />);
    const addBtn = screen.getByRole("button", { name: "Add widget to row" });
    expect(addBtn).toBeDisabled();
    fireEvent.click(addBtn);
    expect(h.createWidget.mutateAsync).not.toHaveBeenCalled();
  });
});
