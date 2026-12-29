import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, fireEvent, waitFor } from "src/utils/test-utils";
import DashboardDetailView from "../DashboardDetailView";

const h = vi.hoisted(() => ({
  createWidget: { mutateAsync: vi.fn(), isPending: false },
  reorderWidgets: { mutateAsync: vi.fn(), mutate: vi.fn(), isPending: false },
  dashboard: null,
  refetch: vi.fn(),
  navigate: vi.fn(),
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardDetail: () => ({
    data: h.dashboard,
    isLoading: false,
    isError: false,
    error: null,
    refetch: h.refetch,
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

const LOADED_AT = "2026-12-23T10:00:00.000000Z";
const LATEST_AT = "2026-12-23T10:05:00.000000Z";
const NEW_WIDGET_EDITOR = "/dashboard/dashboards/dash-1/widget/w-new";

const dashboardWith = (updatedAt, widgets) => ({
  id: "dash-1",
  name: "My Dash",
  updated_at: updatedAt,
  widgets: widgets.map(([id, position, width]) => ({
    id,
    name: `Widget ${id}`,
    position,
    width,
    height: 4,
  })),
});

const freshRead = (widgets) => ({
  isSuccess: true,
  data: dashboardWith(LATEST_AT, widgets),
});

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
  h.dashboard = dashboardWith(LOADED_AT, [["w-1", 0, 12]]);
  h.refetch.mockReset();
  h.navigate.mockReset();
});

describe("DashboardDetailView add-to-row double-click guard", () => {
  it("ignores a second click while widget creation is in flight and disables the button", async () => {
    const createDeferred = deferred();
    h.createWidget.mutateAsync.mockReturnValue(createDeferred.promise);
    h.refetch.mockResolvedValue(
      freshRead([
        ["w-1", 0, 12],
        ["w-new", 1, 6],
      ]),
    );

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

    await waitFor(() => expect(addBtn).toBeEnabled());
    expect(h.reorderWidgets.mutateAsync).toHaveBeenCalledTimes(1);
    expect(h.reorderWidgets.mutateAsync).toHaveBeenCalledWith({
      dashboardId: "dash-1",
      order: [
        { id: "w-1", width: 6 },
        { id: "w-new", width: 6 },
      ],
      expectedUpdatedAt: LATEST_AT,
    });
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

describe("DashboardDetailView add-to-row layout guard", () => {
  // Rows as loaded: [w-a, w-b] and [w-c].
  const addToFirstRow = async () => {
    render(<DashboardDetailView />);
    const [addBtn] = screen.getAllByRole("button", {
      name: "Add widget to row",
    });
    fireEvent.click(addBtn);
    expect(addBtn).toBeDisabled();
    await waitFor(() => expect(addBtn).toBeEnabled());
  };

  beforeEach(() => {
    h.dashboard = dashboardWith(LOADED_AT, [
      ["w-a", 0, 6],
      ["w-b", 1, 6],
      ["w-c", 2, 12],
    ]);
    h.createWidget.mutateAsync.mockResolvedValue({
      data: { result: { id: "w-new" } },
    });
  });

  it("keeps a width set in another session and sends the current layout timestamp", async () => {
    h.refetch.mockResolvedValue(
      freshRead([
        ["w-a", 0, 6],
        ["w-b", 1, 6],
        ["w-c", 2, 4],
        ["w-new", 2, 4],
      ]),
    );

    await addToFirstRow();

    expect(h.createWidget.mutateAsync).toHaveBeenCalledWith({
      dashboardId: "dash-1",
      data: {
        name: "Untitled widget",
        query_config: {},
        chart_config: {},
        width: 4,
        height: 4,
        position: 2,
      },
    });
    expect(h.createWidget.mutateAsync.mock.invocationCallOrder[0]).toBeLessThan(
      h.refetch.mock.invocationCallOrder[0],
    );
    expect(h.reorderWidgets.mutateAsync).toHaveBeenCalledTimes(1);
    expect(h.reorderWidgets.mutateAsync).toHaveBeenCalledWith({
      dashboardId: "dash-1",
      order: [
        { id: "w-a", width: 4 },
        { id: "w-b", width: 4 },
        { id: "w-new", width: 4 },
        { id: "w-c", width: 4 },
      ],
      expectedUpdatedAt: LATEST_AT,
    });
    expect(h.navigate).toHaveBeenCalledWith(NEW_WIDGET_EDITOR);
  });

  it.each([
    [
      "the row is full",
      () =>
        freshRead([
          ["w-a", 0, 3],
          ["w-b", 1, 3],
          ["w-d", 2, 3],
          ["w-e", 3, 3],
          ["w-c", 4, 12],
          ["w-new", 2, 4],
        ]),
    ],
    [
      "the row is gone",
      () =>
        freshRead([
          ["w-c", 0, 12],
          ["w-new", 2, 4],
        ]),
    ],
    [
      "the layout cannot be read",
      () => ({ isSuccess: false, data: h.dashboard }),
    ],
  ])("opens the new widget without a reorder when %s", async (_, read) => {
    h.refetch.mockResolvedValue(read());

    await addToFirstRow();

    expect(h.reorderWidgets.mutateAsync).not.toHaveBeenCalled();
    expect(h.navigate).toHaveBeenCalledWith(NEW_WIDGET_EDITOR);
  });

  it("stays on the dashboard when the reorder is refused with a conflict", async () => {
    h.refetch.mockResolvedValue(
      freshRead([
        ["w-a", 0, 6],
        ["w-b", 1, 6],
        ["w-c", 2, 12],
        ["w-new", 2, 4],
      ]),
    );
    h.reorderWidgets.mutateAsync.mockRejectedValue({ statusCode: 409 });

    await addToFirstRow();

    expect(h.reorderWidgets.mutateAsync).toHaveBeenCalledTimes(1);
    expect(h.navigate).not.toHaveBeenCalled();
  });
});
