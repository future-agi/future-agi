/* eslint-disable react/prop-types */
import React from "react";
import Box from "@mui/material/Box";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  render,
  renderWithRouter,
  screen,
} from "src/utils/test-utils";

// The three Agents-area pages share one top offset for the page header and
// one top offset for the empty state (listPageLayout), not three values.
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

const { LIST_PAGE_PT, LIST_EMPTY_PT, LIST_EMPTY_PT_NO_TABS } = await import(
  "src/sections/common/ux/listPageLayout"
);
const { default: Scenarios } = await import("../scenarios/Scenarios");
const { default: SimulationAgentEmptyScreen } = await import(
  "src/sections/agents/SimulationAgentEmptyScreen"
);
const { default: AgentEmptyState } = await import(
  "src/sections/agent-playground/AgentEmptyState"
);
const { default: ConnectedAgentsView } = await import(
  "src/sections/agent-playground/connected/ConnectedAgentsView"
);
const { default: SimulationScenarioEmptyScreen } = await import(
  "../scenarios/SimulationScenarioEmptyScreen"
);

// What theme spacing step n is, in px, whatever unit the theme uses.
const spacing = (n) => {
  const probe = render(<Box sx={{ pt: n }} data-testid="probe" />);
  const px = parseFloat(
    getComputedStyle(probe.getByTestId("probe")).paddingTop,
  );
  probe.unmount();
  return px;
};
// The padding the element's own ancestors give above it, nearest first.
const firstTopPad = (el) => {
  for (let node = el.parentElement; node; node = node.parentElement) {
    const pad = parseFloat(getComputedStyle(node).paddingTop);
    if (pad > 0) return pad;
  }
  return 0;
};

beforeEach(() => h.get.mockReset());
afterEach(cleanup);

describe("shared list-page offsets", () => {
  it("puts the Scenarios header at the Agents header's top offset", async () => {
    h.get.mockResolvedValue({ data: { results: [], count: 0 } });
    renderWithRouter(
      <QueryClientProvider client={new QueryClient()}>
        <Scenarios />
      </QueryClientProvider>,
    );
    const title = await screen.findByText("Scenarios");
    // The page box's top padding, the first one above the header.
    let top = 0;
    for (
      let node = title.parentElement;
      node && !top;
      node = node.parentElement
    )
      top = parseFloat(getComputedStyle(node).paddingTop) || 0;
    expect(top).toBe(spacing(LIST_PAGE_PT));
  });

  it("gives the real Connected agents empty state the Agents offset", async () => {
    h.get.mockResolvedValue({ data: { results: [], count: 0 } });
    renderWithRouter(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectedAgentsView />
      </QueryClientProvider>,
    );
    const title = await screen.findByText("No connected agents yet");
    // The empty state's own root box, not the design system's min(16vh, 160px).
    expect(firstTopPad(title)).toBe(spacing(LIST_EMPTY_PT));
  });

  it("adds the missing tab row's height to the Scenarios empty state", () => {
    expect(LIST_EMPTY_PT_NO_TABS).toBeGreaterThan(LIST_EMPTY_PT);
    renderWithRouter(
      <QueryClientProvider client={new QueryClient()}>
        <SimulationScenarioEmptyScreen underHeader />
      </QueryClientProvider>,
    );
    expect(firstTopPad(screen.getByText("No scenarios yet"))).toBe(
      spacing(LIST_EMPTY_PT_NO_TABS),
    );
  });

  it.each([
    ["agents", () => <AgentEmptyState />, "No agents yet"],
    ["connected agents", () => <SimulationAgentEmptyScreen />, null],
  ])("gives the %s empty state the shared top offset", (_n, make, title) => {
    const { container } = renderWithRouter(
      <QueryClientProvider client={new QueryClient()}>
        {make()}
      </QueryClientProvider>,
    );
    const anchor = title
      ? screen.getByText(title)
      : container.querySelector("h1, h2, h3, h4, h5, h6, p, span");
    expect(firstTopPad(anchor)).toBe(spacing(LIST_EMPTY_PT));
  });
});
