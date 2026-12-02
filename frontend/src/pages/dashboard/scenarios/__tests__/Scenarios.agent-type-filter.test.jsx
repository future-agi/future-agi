import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

import Scenarios from "../Scenarios";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: { scenarios: { list: "/simulate/scenarios/" } },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/scenarios/DeleteScenarioDialog", () => ({
  default: () => null,
}));
vi.mock("src/components/scenarios/EditScenarioDialog", () => ({
  default: () => null,
}));
vi.mock("src/components/scenarios/ScenariosActionMenu", () => ({
  default: () => null,
}));
vi.mock("../SimulationScenarioEmptyScreen", () => ({
  default: () => <div>Create your first scenario</div>,
}));

const LIST_URL = "/simulate/scenarios/";

const scenario = (id, agentType) => ({
  id,
  name: `Scenario ${id}`,
  agent_type: agentType,
  dataset_rows: 3,
  status: "completed",
  scenario_type: "dataset",
  created_at: "2026-11-01T00:00:00Z",
});

const listResponse = (results, count = results.length) => ({
  data: { count, results },
});

const listCalls = () =>
  mocks.get.mock.calls.filter(([url]) => url === LIST_URL);
const lastParams = () => listCalls().at(-1)[1].params;

const renderScenarios = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  renderWithRouter(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <Scenarios />
      </QueryClientProvider>
    </HelmetProvider>,
  );
  return client;
};

const typeFilter = () => screen.getByRole("combobox", { name: "Agent type" });

const pickType = (label) => {
  fireEvent.mouseDown(typeFilter());
  fireEvent.click(
    within(screen.getByRole("listbox")).getByRole("option", { name: label }),
  );
};

describe("Scenarios agent type filter", () => {
  beforeEach(() => {
    mocks.get.mockReset();
  });

  it("starts on All agent types and sends no agent_type", async () => {
    mocks.get.mockResolvedValue(
      listResponse([scenario("a", "inbound"), scenario("b", "chat")]),
    );
    renderScenarios();

    expect(await screen.findByText("1–2 of 2")).toBeInTheDocument();
    expect(typeFilter()).toHaveTextContent("All agent types");
    expect(listCalls()[0][1]).toEqual({
      params: { page: 1, limit: 25, search: "" },
    });
    listCalls().forEach(([, { params }]) =>
      expect(Object.keys(params)).not.toContain("agent_type"),
    );
  });

  it.each([
    ["Voice", "voice"],
    ["Chat", "text"],
  ])("picking %s requests agent_type=%s from page 1", async (label, value) => {
    mocks.get.mockResolvedValue(listResponse([scenario("a", "inbound")], 60));
    renderScenarios();
    await screen.findByText("1–25 of 60");

    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    await waitFor(() => expect(lastParams().page).toBe(2));

    pickType(label);

    await waitFor(() =>
      expect(lastParams()).toEqual({
        page: 1,
        limit: 25,
        search: "",
        agent_type: value,
      }),
    );
    // The new type is never asked for on the old page.
    const typedPages = listCalls()
      .map(([, { params }]) => params)
      .filter((params) => params.agent_type === value)
      .map((params) => params.page);
    expect(typedPages.every((p) => p === 1)).toBe(true);
    expect(typeFilter()).toHaveTextContent(label);
  });

  it("sends the type together with the search text", async () => {
    mocks.get.mockResolvedValue(listResponse([scenario("a", "inbound")]));
    renderScenarios();
    await screen.findByText("1–1 of 1");

    pickType("Voice");
    fireEvent.change(screen.getByPlaceholderText("Search"), {
      target: { value: "refund" },
    });

    // The search is debounced before it reaches the request.
    await waitFor(
      () =>
        expect(lastParams()).toEqual({
          page: 1,
          limit: 25,
          search: "refund",
          agent_type: "voice",
        }),
      { timeout: 2000 },
    );
  });

  it("drops agent_type again on All agent types", async () => {
    mocks.get.mockResolvedValue(listResponse([scenario("a", "inbound")]));
    renderScenarios();
    await screen.findByText("1–1 of 1");

    pickType("Voice");
    await waitFor(() => expect(lastParams().agent_type).toBe("voice"));

    pickType("All agent types");

    expect(typeFilter()).toHaveTextContent("All agent types");
    await waitFor(() =>
      expect(Object.keys(lastParams())).not.toContain("agent_type"),
    );
  });

  it("keeps the toolbar, not the first-run screen, when no scenario matches", async () => {
    mocks.get.mockImplementation((url, { params }) =>
      Promise.resolve(
        params.agent_type
          ? listResponse([])
          : listResponse([scenario("a", "chat")]),
      ),
    );
    const client = renderScenarios();
    await screen.findByText("1–1 of 1");

    pickType("Voice");

    // Wait for the filtered, empty answer to land: that is when the page
    // used to swap the whole list for the first-run screen.
    await waitFor(() =>
      expect(
        client.getQueryState(["scenarios", 0, 25, "", "voice"])?.status,
      ).toBe("success"),
    );
    // Let the settled result render before checking the page.
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(lastParams().agent_type).toBe("voice");
    expect(screen.getByText("0 of 0")).toBeInTheDocument();
    expect(typeFilter()).toHaveTextContent("Voice");
    expect(screen.getByPlaceholderText("Search")).toBeInTheDocument();
    expect(screen.queryByText("Create your first scenario")).toBeNull();
  });

  it("still shows the first-run screen when there are no scenarios at all", async () => {
    mocks.get.mockResolvedValue(listResponse([]));
    renderScenarios();

    expect(
      await screen.findByText("Create your first scenario"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: "Agent type" }),
    ).not.toBeInTheDocument();
  });
});
