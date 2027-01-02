import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, useLocation, useNavigationType } from "react-router-dom";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/agents/agentConnect", async (importOriginal) => ({
  ...(await importOriginal()),
  useConnectAvailability: () => ({
    data: { readingEnabled: true },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("src/api/harness/releases", () => ({
  useHarnessReleases: () => ({
    data: [],
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

const useMyEnvironments = vi.fn();
vi.mock("src/api/simulate-environments/environments", () => ({
  useMyEnvironments: (...args) => useMyEnvironments(...args),
  useDeleteEnvironment: () => ({ mutate: vi.fn() }),
  myEnvironmentsQueryKey: (...args) => ["simulate-environments", "list", args],
}));

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: [{ id: "u1", name: "Billing" }], total: 1 },
  }),
}));

// The tab imports useEnvironmentsTab for the empty-state CTA; a light stub keeps
// the render focused on the list/empty/error branch.
vi.mock("../hooks/useEnvironmentsTab", () => ({
  default: () => ({ setTab: vi.fn() }),
}));
// A refused delete has its own tests (useDeleteRefusal.test.tsx).
vi.mock("../hooks/useDeleteRefusal", () => ({
  default: () => ({ showDeleteRefusal: vi.fn(), unlockConfirm: null }),
}));

const { default: MyEnvironmentsTab } = await import("../MyEnvironmentsTab");

let location = null;
let navigationType = null;
function LocationProbe() {
  location = useLocation();
  navigationType = useNavigationType();
  return null;
}

// The tab reads the query client to refresh the page it steps back to; the
// list itself is mocked, so the client stays empty.
const renderTab = (route = "/dashboard/simulate/environments", props = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[route]}>
        <MyEnvironmentsTab {...props} />
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

const listResult = (over = {}) => ({
  data: {
    rows: [],
    total: 0,
    statusCounts: { building: 0, running: 0, completed: 2, failed: 1 },
  },
  isLoading: false,
  isPending: false,
  isError: false,
  ...over,
});

const ROWS = Array.from({ length: 25 }, (_, i) => ({
  id: `env-${i}`,
  name: `Env ${i}`,
  status: "ready",
  agentType: "voice",
}));

const lastCall = () => useMyEnvironments.mock.calls.at(-1)[0];
const openMenu = (name) =>
  fireEvent.mouseDown(screen.getByRole("combobox", { name }));
const pick = (name) =>
  fireEvent.click(
    within(screen.getByRole("listbox")).getByRole("option", {
      name: new RegExp(`^${name}`),
    }),
  );

describe("MyEnvironmentsTab", () => {
  beforeEach(() => useMyEnvironments.mockReset());

  it("shows an automatic adaptation in My environments and opens its Runs tab", () => {
    useMyEnvironments.mockReturnValue(
      listResult({
        data: {
          rows: [
            {
              ...ROWS[0],
              name: "Banking · Agent",
              status: "building",
              adapting: true,
            },
          ],
          total: 1,
        },
      }),
    );
    renderTab();
    expect(screen.getByText("Adapting")).toBeVisible();
    fireEvent.click(screen.getByText("Banking · Agent"));
    expect(location.pathname + location.search).toBe(
      "/dashboard/simulate/environments/env-0?tab=runs",
    );
  });

  it.each([
    [
      "the server's reason",
      { statusCode: 400, detail: "an organization is required" },
      "an organization is required",
    ],
    [
      "a plain line for a server failure",
      { statusCode: 500, message: "KeyError: 'organization'" },
      "Something went wrong.",
    ],
  ])("shows %s when the list request fails", (_, error, line) => {
    useMyEnvironments.mockReturnValue({
      data: undefined,
      error,
      isLoading: false,
      isPending: false,
      isError: true,
      refetch: vi.fn(),
    });
    renderTab();
    expect(
      screen.getByText("Couldn't load your environments."),
    ).toBeInTheDocument();
    expect(screen.getByText(line)).toBeInTheDocument();
    expect(screen.queryByText(/KeyError/)).toBeNull();
  });

  it("shows an error state with a Try again that refetches, when the list request fails", () => {
    const refetch = vi.fn();
    useMyEnvironments.mockReturnValue({
      data: undefined,
      isLoading: false,
      isPending: false,
      isError: true,
      refetch,
    });
    renderTab();
    expect(
      screen.getByText(/Couldn't load your environments/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("listitem", { name: "Build from code" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalled();
  });

  it("shows the inline Build environment catalog when the list is genuinely empty", () => {
    const onPickWay = vi.fn();
    useMyEnvironments.mockReturnValue({
      data: { rows: [], total: 0 },
      isLoading: false,
      isPending: false,
      isError: false,
    });
    renderTab("/dashboard/simulate/environments", { onPickWay });
    const fromCodeRow = screen.getByRole("listitem", {
      name: "Build from code",
    });
    expect(fromCodeRow).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Build from scratch" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Build an environment" }),
    ).toBeNull();
    expect(screen.queryByText(/Couldn't load your environments/i)).toBeNull();

    fireEvent.click(
      within(fromCodeRow).getByRole("button", { name: "Open setup" }),
    );
    expect(onPickWay).toHaveBeenCalledWith("from-code");
  });

  it("reads the filters from the page URL and sends them", () => {
    useMyEnvironments.mockReturnValue(listResult());
    renderTab(
      "/dashboard/simulate/environments?tab=my-environments&status=failed&agent_id=u1",
    );
    expect(lastCall().filters).toEqual({
      search: "",
      status: "failed",
      agentType: "",
      agentId: "u1",
    });
    expect(screen.getByRole("combobox", { name: "Status" })).toHaveTextContent(
      "Failed",
    );
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent(
      "Billing",
    );
  });

  it("writes a filter to the URL in place, and drops it when set back to All", () => {
    useMyEnvironments.mockReturnValue(
      listResult({ data: { rows: ROWS, total: 25 } }),
    );
    renderTab("/dashboard/simulate/environments?tab=my-environments");
    openMenu("Agent type");
    pick("Voice");
    expect(new URLSearchParams(location.search).get("agent_type")).toBe(
      "voice",
    );
    expect(navigationType).toBe("REPLACE");
    openMenu("Agent type");
    pick("All agent types");
    expect(new URLSearchParams(location.search).has("agent_type")).toBe(false);
    expect(new URLSearchParams(location.search).get("tab")).toBe(
      "my-environments",
    );
  });

  it("goes back to the first page when a filter changes", () => {
    useMyEnvironments.mockReturnValue(
      listResult({ data: { rows: ROWS, total: 60 } }),
    );
    renderTab();
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(lastCall().page).toBe(1);
    const before = useMyEnvironments.mock.calls.length;
    openMenu("Agent type");
    pick("Chat");
    const after = useMyEnvironments.mock.calls
      .slice(before)
      .map(([args]) => args);
    // No render may ask for the old page with the new filter (a 404 on a shorter result).
    expect(
      after
        .filter((a) => a.filters.agentType === "chat")
        .every((a) => a.page === 0),
    ).toBe(true);
    expect(lastCall().page).toBe(0);
    expect(lastCall().filters.agentType).toBe("chat");
  });

  it("says no match, not the first-run state, when filters empty the list", () => {
    useMyEnvironments.mockReturnValue(listResult());
    renderTab(
      "/dashboard/simulate/environments?tab=my-environments&status=failed&agent_id=u1",
    );
    expect(
      screen.getByText("No environments match these filters"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("listitem", { name: "Build from code" }),
    ).toBeNull();
    fireEvent.click(screen.getAllByRole("button", { name: /^Clear/ })[0]);
    expect(location.search).toBe("?tab=my-environments");
  });

  it("shows nothing, not the empty message, while the first load is on its way", () => {
    useMyEnvironments.mockReturnValue(
      listResult({ data: undefined, isLoading: true, isPending: true }),
    );
    renderTab();
    expect(
      screen.queryByRole("listitem", { name: "Build from code" }),
    ).toBeNull();
    expect(
      screen.queryByPlaceholderText(
        "Search by environment or agent name, repository or exact ID",
      ),
    ).toBeNull();
  });

  it("treats a search of only spaces as no filter", () => {
    useMyEnvironments.mockReturnValue(listResult());
    renderTab(
      "/dashboard/simulate/environments?tab=my-environments&search=%20%20%20",
    );
    expect(
      screen.getByRole("listitem", { name: "Build from code" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Build an environment" }),
    ).toBeNull();
    expect(
      screen.queryByText("No environments match these filters"),
    ).toBeNull();
  });

  it("offers one Clear when nothing matches", () => {
    useMyEnvironments.mockReturnValue(listResult());
    renderTab(
      "/dashboard/simulate/environments?tab=my-environments&status=failed",
    );
    expect(
      screen.getByText("No environments match these filters"),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /^Clear/ })).toHaveLength(1);
  });
});
