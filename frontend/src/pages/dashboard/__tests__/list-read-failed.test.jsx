/* eslint-disable react/prop-types */
import React from "react";
import Box from "@mui/material/Box";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";

// A failed list read is not an empty list and not an endless skeleton: the
// page says it could not load the list and offers Try again, which reads the
// list again. The API rejects with a 500; the pages, the shared error state
// and the shared pager are real, the table grid is a small stand-in.
const h = vi.hoisted(() => ({
  get: vi.fn(),
  Null: () => null,
  noop: () => {},
}));

vi.mock("src/utils/axios", () => ({
  default: { get: h.get, post: h.noop, delete: h.noop },
  endpoints: {
    agentDefinitions: { list: "/agent-definitions/" },
    scenarios: { list: "/scenarios/" },
    agentPlayground: { listGraphs: "/graphs/" },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: h.noop,
  handleOnDocsClicked: h.noop,
  Events: {},
  PropertyName: {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", () => ({ default: h.Null }));
vi.mock("src/components/svg-color", () => ({ default: h.Null }));
vi.mock("react-helmet-async", () => ({ Helmet: h.Null }));
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, isLoading, emptyMessage }) => (
    <div data-testid="grid">
      {isLoading ? "loading" : data.length ? "rows" : emptyMessage}
    </div>
  ),
  DataTablePagination: () => <div data-testid="pager" />,
}));
vi.mock("src/components/data-table/DataTablePagination", () => ({
  default: () => <div data-testid="pager" />,
}));
vi.mock("src/components/agent-definitions/DeleteAgentDefinitionDialog", () => ({
  default: h.Null,
}));
vi.mock("src/components/scenarios/DeleteScenarioDialog", () => ({
  default: h.Null,
}));
vi.mock("src/components/scenarios/EditScenarioDialog", () => ({
  default: h.Null,
}));
vi.mock("src/components/scenarios/ScenariosActionMenu", () => ({
  default: h.Null,
}));
vi.mock("src/sections/agent-playground/components/DeleteAgentsDialog", () => ({
  default: h.Null,
}));
vi.mock("src/api/agent-playground/agent-playground", () => ({
  useCreateGraph: () => ({ mutate: h.noop, isPending: false }),
  useDeleteGraphs: () => ({ mutate: h.noop, isPending: false }),
}));
vi.mock("src/sections/agent-playground/hooks/useCanEditAgent", () => ({
  default: () => true,
}));
vi.mock("src/sections/agent-playground/store", () => ({
  useAgentPlaygroundStoreShallow: (sel) => sel({ setCurrentAgent: h.noop }),
}));

const { default: AgentDefinitions } = await import(
  "../agent-definitions/AgentDefinitions"
);
const { default: Scenarios } = await import("../scenarios/Scenarios");
const { default: AgentListView } = await import(
  "src/sections/agent-playground/AgentListView/AgentListView"
);

const failure = () =>
  Object.assign(new Error("Request failed with status code 500"), {
    response: { status: 500, data: { detail: "boom" } },
  });

const LISTS = [
  ["agent definitions", AgentDefinitions, "agent definitions"],
  ["scenarios", Scenarios, "scenarios"],
  ["agents", AgentListView, "agents"],
];

const mount = (Page) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return renderWithRouter(
    <QueryClientProvider client={client}>
      <Page />
    </QueryClientProvider>,
  );
};

beforeEach(() => h.get.mockReset());
afterEach(cleanup);

describe.each(LISTS)("%s list when its read fails", (_name, Page, thing) => {
  it("says it could not load the list, not that it is empty or loading", async () => {
    h.get.mockRejectedValueOnce(failure());
    mount(Page);
    expect(await screen.findByText(`Couldn't load ${thing}`)).toBeVisible();
    expect(screen.getByText("Try again in a moment.")).toBeVisible();
    expect(screen.queryByTestId("grid")).toBeNull();
    expect(screen.queryByTestId("pager")).toBeNull();
    expect(screen.queryByText(/No .* found/)).toBeNull();
    expect(screen.getByRole("alert").textContent).not.toMatch(
      /500|status code|boom/,
    );
  });

  it("Try again reads the list again and shows it when it works", async () => {
    h.get.mockRejectedValueOnce(failure());
    h.get.mockResolvedValue({
      data: {
        results: [],
        count: 0,
        result: { graphs: [], metadata: { total_count: 0 } },
      },
    });
    mount(Page);
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.queryByText(`Couldn't load ${thing}`)).toBeNull(),
    );
  });
});

describe.each([
  ["scenarios", Scenarios],
  ["agents", AgentListView],
])("%s list toolbar while its read fails", (_name, Page) => {
  it("hides search, so the page does not read as an empty result", async () => {
    h.get.mockRejectedValueOnce(failure());
    mount(Page);
    await screen.findByRole("alert");
    expect(screen.queryByPlaceholderText("Search")).toBeNull();
  });
});

describe("scenarios page header", () => {
  const emptyList = {
    data: { results: [], count: 0 },
  };

  it("keeps its title and Add scenario action when the list is empty", async () => {
    h.get.mockResolvedValue(emptyList);
    mount(Scenarios);
    await screen.findByText("No scenarios yet");
    expect(screen.getByRole("button", { name: "Add scenario" })).toBeVisible();
    expect(screen.getByText("Scenarios")).toBeVisible();
  });

  it("keeps its title after Try again loads an empty list", async () => {
    h.get.mockRejectedValueOnce(failure());
    h.get.mockResolvedValue(emptyList);
    mount(Scenarios);
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await screen.findByText("No scenarios yet");
    expect(screen.getByRole("button", { name: "Add scenario" })).toBeEnabled();
    expect(screen.getByText("Scenarios")).toBeVisible();
  });
});

describe("scenarios page while its read fails", () => {
  it("disables Add scenario and says why on hover", async () => {
    h.get.mockRejectedValueOnce(failure());
    mount(Scenarios);
    await screen.findByRole("alert");
    const add = screen.getByRole("button", { name: "Add scenario" });
    expect(add).toBeDisabled();
    fireEvent.mouseOver(add.parentElement);
    expect(
      await screen.findByText("The scenarios list didn't load."),
    ).toBeVisible();
  });

  it("enables Add scenario again after Try again works", async () => {
    h.get.mockRejectedValueOnce(failure());
    h.get.mockResolvedValue({
      data: { results: [{ id: "s1", name: "One" }], count: 1 },
    });
    mount(Scenarios);
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Add scenario" }),
      ).toBeEnabled(),
    );
  });

  it("shows a single Add scenario on the empty screen", async () => {
    h.get.mockResolvedValue({ data: { results: [], count: 0 } });
    mount(Scenarios);
    await screen.findByText("No scenarios yet");
    expect(
      screen.getAllByRole("button", { name: "Add scenario" }),
    ).toHaveLength(1);
  });
});

describe("scenarios page gutter", () => {
  it("sits at the same 24 px gutter as the Agents page", async () => {
    h.get.mockResolvedValue({ data: { results: [], count: 0 } });
    mount(Scenarios);
    const title = await screen.findByText("Scenarios");
    let gutter = 0;
    for (let node = title.parentElement; node; node = node.parentElement) {
      const pad = parseFloat(getComputedStyle(node).paddingLeft);
      if (Number.isFinite(pad)) gutter = Math.max(gutter, pad);
    }
    // 24 px: the same as the theme's spacing step 3, whatever unit it uses.
    const ref = document.createElement("div");
    const probe = render(<Box sx={{ p: 3 }} data-testid="gutter-probe" />);
    const want = parseFloat(
      getComputedStyle(probe.getByTestId("gutter-probe")).paddingLeft,
    );
    ref.remove();
    expect(gutter).toBe(want);
  });
});
