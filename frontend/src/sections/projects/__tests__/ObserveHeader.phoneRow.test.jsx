/* eslint-disable react/prop-types */
import { Dialog, DialogTitle } from "@mui/material";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  renderWithRouter,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import ObserveHeader from "../ObserveHeader";
import ObserveToolbar from "../LLMTracing/ObserveToolbar";
import { OBSERVE_LIST_REFRESH_EVENT } from "../observeEvents";

const project = "project-1";
const projectName = "Support agent production replica";
const searchLabel = "Search input or output";
const editTags = vi.hoisted(() => vi.fn());

vi.mock("../LLMTracing/common", () => ({
  useProjectList: () => ({
    data: [{ id: "project-1", name: "Support agent production replica" }],
  }),
  DOC_LINKS: { llmTracing: "https://example.test/tracing" },
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({}),
}));
vi.mock("../EnvironmentPicker", () => ({
  default: () => <button type="button">Environment</button>,
}));
vi.mock("../project-automation-rules", () => ({
  default: () => <button type="button">Automation rules</button>,
}));
vi.mock("src/sections/project/TagEditor", () => ({
  default: () => <div onClick={editTags}>Edit tags</div>,
}));
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));
vi.mock("src/components/share-dialog", () => ({
  ShareDialog: ({ open }) => (
    <Dialog open={open} aria-labelledby="share-title">
      <DialogTitle id="share-title">Share project</DialogTitle>
    </Dialog>
  ),
}));
vi.mock("../../project-detail/ConfigureProject", () => ({
  default: ({ open }) => (
    <Dialog open={open} aria-labelledby="configure-title">
      <DialogTitle id="configure-title">Configure project</DialogTitle>
    </Dialog>
  ),
}));
vi.mock("../LLMTracing/BulkExportScheduleDialog", () => ({
  default: ({ schedule, onClose }) => (
    <Dialog open onClose={onClose} aria-labelledby="schedule-title">
      <DialogTitle id="schedule-title">
        {schedule ? "Schedule setup" : "Format options"}
      </DialogTitle>
      <button type="button" onClick={onClose}>
        Dismiss
      </button>
    </Dialog>
  ),
}));
vi.mock("../LLMTracing/TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../LLMTracing/BulkActionsBar", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

function renderObserve(width, { toolbar = true } = {}) {
  vi.stubGlobal("matchMedia", (query) => ({
    matches: query.includes("max-width:599.95px") && width < 600,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  const refreshData = vi.fn();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  renderWithRouter(
    <QueryClientProvider client={client}>
      <Routes>
        <Route
          path="/dashboard/observe/:observeId/*"
          element={
            <>
              <div data-testid="header">
                <ObserveHeader text="LLM Tracing" refreshData={refreshData} />
              </div>
              {toolbar && (
                <div data-testid="toolbar">
                  <ObserveToolbar
                    mode="traces"
                    dateLabel="Past 7D"
                    dateFilter={{ dateOption: "7D" }}
                    columns={[]}
                    cellHeight="Short"
                    viewMode="graph"
                    selectedCount={0}
                    isFilterOpen={false}
                    groupBy="trace"
                    onGroupByChange={() => {}}
                    onInputOutputSearchChange={() => {}}
                    onToggleBookmarked={() => {}}
                    onAddEvals={() => {}}
                  />
                </div>
              )}
            </>
          }
        />
      </Routes>
    </QueryClientProvider>,
    { route: `/dashboard/observe/${project}/llm-tracing` },
  );
  return refreshData;
}

const openActions = async (user) => {
  const more = screen.getByRole("button", { name: "Project actions" });
  expect(more).toHaveAttribute("aria-haspopup", "dialog");
  expect(more).toHaveAttribute("aria-expanded", "false");
  act(() => more.focus());
  await user.keyboard("{Enter}");
  expect(more).toHaveAttribute("aria-expanded", "true");
  return screen.findByRole("dialog", { name: "Project actions" });
};

const button = (root, name) => within(root).getByRole("button", { name });

afterEach(() => vi.unstubAllGlobals());

describe("Observe project controls across widths", () => {
  it.each([360, 390])(
    "keeps only Back, project and More in the %ipx header",
    async (width) => {
      const user = userEvent.setup();
      renderObserve(width);
      const header = screen.getByTestId("header");
      expect(button(header, "Back")).toHaveTextContent(/^$/);
      expect(button(header, projectName)).toHaveAttribute("title", projectName);
      expect(within(header).getAllByRole("button")).toHaveLength(3);
      expect(
        screen.queryByRole("switch", { name: /Auto refresh/ }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Environment" }),
      ).not.toBeInTheDocument();

      const actions = await openActions(user);
      for (const name of [
        "Environment",
        "Automation rules",
        "Edit project tags",
        "Export all rows",
        "Export options",
        "Schedule export",
        "Manage schedules",
        "View Docs",
        "Settings",
        "Share",
      ]) {
        expect(button(actions, name)).toBeVisible();
      }
      const edit = button(actions, "Edit project tags");
      editTags.mockClear();
      act(() => edit.focus());
      await user.keyboard("{Enter}");
      expect(editTags).toHaveBeenCalledTimes(1);
      expect(within(actions).getByText(/Last updated/)).toBeVisible();
      const auto = within(actions).getByRole("switch", {
        name: "Auto refresh (10s)",
      });
      expect(auto).not.toBeChecked();
      act(() => auto.focus());
      await user.keyboard(" ");
      expect(auto).toBeChecked();
      await user.keyboard(" ");
      await user.keyboard("{Escape}");
      expect(
        screen.queryByRole("dialog", { name: "Project actions" }),
      ).not.toBeInTheDocument();
      expect(button(header, "Project actions")).toHaveFocus();
    },
  );

  it.each([
    ["Schedule export", "Schedule setup"],
    ["Settings", "Configure project"],
    ["Share", "Share project"],
  ])(
    "keeps the dialog from %s open after closing More",
    async (action, dialog) => {
      const user = userEvent.setup();
      renderObserve(390);
      const actions = await openActions(user);
      await user.click(button(actions, action));
      expect(await screen.findByRole("dialog", { name: dialog })).toBeVisible();
      expect(
        screen.queryByRole("dialog", { name: "Project actions" }),
      ).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Project actions", hidden: true }),
      ).toHaveAttribute("aria-expanded", "false");
    },
  );

  it("puts reload in the search row and uses the header's manual reload paths", async () => {
    const user = userEvent.setup();
    const refresh = renderObserve(390);
    const toolbar = screen.getByTestId("toolbar");
    const input = within(toolbar).getByRole("textbox", { name: searchLabel });
    const reload = await within(toolbar).findByRole("button", {
      name: "Reload data",
    });
    expect(input.closest(".MuiTextField-root").parentElement).toContainElement(
      reload,
    );
    expect(screen.getAllByRole("button", { name: "Reload data" })).toHaveLength(
      1,
    );

    const exact = vi.fn();
    const rows = vi.fn();
    window.addEventListener("observe-refresh", exact);
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, rows);
    try {
      await user.click(reload);
      expect(refresh).toHaveBeenCalledWith({ includeAggregations: false });
      expect(exact.mock.calls[0][0].detail).toEqual({ observeId: project });
      expect(rows).not.toHaveBeenCalled();
      act(() =>
        window.dispatchEvent(
          new CustomEvent("observe-aggregation-refresh-state", {
            detail: { observeId: project, sourceId: "chart", refreshing: true },
          }),
        ),
      );
      await user.click(button(toolbar, "Reload rows (charts are refreshing)"));
      expect(refresh).toHaveBeenCalledTimes(2);
      expect(exact).toHaveBeenCalledTimes(1);
      expect(rows.mock.calls[0][0].detail).toEqual({ observeId: project });
    } finally {
      window.removeEventListener("observe-refresh", exact);
      window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, rows);
    }
  });

  it("keeps reload available in project actions on a page without a toolbar", async () => {
    const user = userEvent.setup();
    const refresh = renderObserve(390, { toolbar: false });
    const actions = await openActions(user);
    await user.click(button(actions, "Reload data"));
    expect(refresh).toHaveBeenCalledWith({ includeAggregations: false });
  });

  it("keeps search, reload, Filter and More in one phone row and moves date and Evaluate into More", async () => {
    const user = userEvent.setup();
    renderObserve(360);
    const toolbar = screen.getByTestId("toolbar");
    const search = within(toolbar).getByRole("textbox", { name: searchLabel });
    expect(search).toHaveAttribute("placeholder", searchLabel);
    expect(
      within(toolbar).getByText(searchLabel, { selector: "label" }),
    ).not.toBeVisible();

    const more = button(toolbar, "More view actions");
    const row = more.parentElement;
    const searchGroup = search.closest(".MuiTextField-root").parentElement;
    expect(searchGroup.parentElement).toBe(row);
    expect(searchGroup).toContainElement(button(toolbar, "Reload data"));
    expect(button(toolbar, "Filter").parentElement).toBe(row);
    expect(row).toHaveStyle({
      display: "flex",
      flexDirection: "row",
      flexWrap: "nowrap",
    });
    expect(
      within(toolbar).queryByRole("button", { name: /^(?:Past )?7D$/ }),
    ).not.toBeInTheDocument();
    expect(
      within(toolbar).queryByRole("button", { name: "Evaluate" }),
    ).not.toBeInTheDocument();

    await user.click(more);
    const options = await screen.findByRole("dialog", {
      name: "Trace list options",
    });
    const dateRange = within(options).getByRole("group", {
      name: "Date range",
    });
    expect(dateRange).toBeVisible();
    const date = button(dateRange, "Past 7D");
    expect(date).toHaveTextContent(/^Past 7D$/);
    expect(date).toHaveAttribute("aria-pressed", "true");
    const evaluate = within(options).getByRole("group", { name: "Evaluate" });
    expect(within(evaluate).getByText("Evaluate")).toBeVisible();
    expect(button(evaluate, /^Add evaluators\b/)).toBeVisible();
  });

  it.each([600, 1440])(
    "keeps the %ipx controls and date and search labels inline",
    (width) => {
      renderObserve(width);
      const header = screen.getByTestId("header");
      expect(button(header, "Back")).toHaveTextContent("Back");
      for (const name of [
        "Environment",
        "Automation rules",
        "Reload data",
        "Export all rows",
        "Schedule export",
      ]) {
        expect(button(header, name)).toBeVisible();
      }
      expect(within(header).getByText("Edit tags")).toBeVisible();
      expect(
        within(header).getByRole("switch", {
          name: "Enabling Auto-refresh updates the data every 10 seconds",
        }),
      ).toBeVisible();
      expect(
        screen.queryByRole("button", { name: "Project actions" }),
      ).not.toBeInTheDocument();
      const toolbar = screen.getByTestId("toolbar");
      expect(
        within(toolbar).getByText(searchLabel, { selector: "label" }),
      ).toBeVisible();
      expect(button(toolbar, "Past 7D")).toHaveTextContent(/^Past 7D$/);
      expect(
        within(toolbar).queryByRole("button", { name: "Reload data" }),
      ).not.toBeInTheDocument();
    },
  );
});
