import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import CssBaseline from "@mui/material/CssBaseline";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";
import {
  resetEnvironmentsStore,
  useEnvironmentsStore,
} from "../store/useEnvironmentsStore";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
// The test setup lets everyone edit; here the role decides.
vi.unmock("src/sections/simulate/environments/hooks/useSimulationAccess");

// The persona list has its own tests; a stub proves the tab mounts it and
// shows the toolbar actions the tab hands it.
vi.mock("src/sections/persona/PersonaListView", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ toolbarActions }) => (
    <div>
      persona-list-stub
      <div data-testid="persona-toolbar-actions">{toolbarActions}</div>
    </div>
  ),
}));

vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn(),
  deleteHarnessEnvironment: vi.fn(),
}));

vi.mock("src/api/harness/releases", async (importOriginal) => ({
  ...(await importOriginal()),
  useHarnessReleases: () => ({ data: [], isLoading: false, error: null }),
  useHarnessCatalogue: () => ({
    data: { results: [], total: 0, filtered_total: 0, facets: {} },
    isLoading: false,
    isFetching: false,
    error: null,
    refetch: vi.fn(),
  }),
  useRecordCatalogueInterest: () => ({
    mutateAsync: vi.fn(),
    isPending: false,
  }),
  useAddCatalogueOpenEnvironment: () => ({
    mutateAsync: vi.fn(),
    isPending: false,
  }),
}));

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

const { listHarnessEnvironments } = await import(
  "src/api/simulate-environments/harnessEnvironments"
);
const { Events, PropertyName, trackEvent } = await import("src/utils/Mixpanel");
const { default: EnvironmentsHome } = await import("../EnvironmentsHome");
const { NEW_ENVIRONMENT, clearReturnToTopic, saveReturnToTopic } = await import(
  "../workspace/returnToTopic"
);

// The My Environments tab reads from the harness-environments list; one row
// whose name is a table-only value proves the list rendered.
const HARNESS_ENVS = {
  count: 1,
  next: null,
  previous: null,
  total_pages: 1,
  current_page: 1,
  results: [
    {
      id: "job-billing",
      name: "Billing Chat Agent",
      description: null,
      source_kind: "github",
      agent_type: "chat",
      status: "running",
      stage: "running",
      scenario_count: 0,
      tools_count: null,
      last_updated: "2026-09-15T11:00:00Z",
      created_at: "2026-09-14T09:00:00Z",
    },
  ],
};

const theme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

let lastSearch = "";
function LocationProbe() {
  lastSearch = useLocation().search;
  return null;
}

const renderHome = (route, role) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter initialEntries={[route]}>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <CssBaseline />
          <AuthContext.Provider value={{ authenticated: true, role }}>
            <EnvironmentsHome />
          </AuthContext.Provider>
          <LocationProbe />
        </ThemeProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
};

describe("EnvironmentsHome", () => {
  beforeAll(() => {
    Element.prototype.scrollIntoView = vi.fn();
  });

  // This tree's first render is slow on a busy runner; tests check behaviour, not its speed.
  beforeAll(async () => {
    resetEnvironmentsStore();
    listHarnessEnvironments.mockResolvedValue(HARNESS_ENVS);
    renderHome("/dashboard/simulate/environments");
    await screen.findByText("Billing Chat Agent", {}, { timeout: 20000 });
    cleanup();
  });

  beforeEach(() => {
    resetEnvironmentsStore();
    lastSearch = "";
    trackEvent.mockClear();
    listHarnessEnvironments.mockReset();
    listHarnessEnvironments.mockResolvedValue(HARNESS_ENVS);
  });

  it("defaults to the My Environments tab with the list", async () => {
    renderHome("/dashboard/simulate/environments");

    expect(
      screen.getByRole("tab", { name: /^My environments/ }),
    ).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Billing Chat Agent")).toBeInTheDocument();
  });

  it.each(["workspace_viewer", "Viewer"])(
    "keeps Build environment off for %s, with the reason",
    async (role) => {
      renderHome("/dashboard/simulate/environments", role);
      expect(
        await screen.findByRole("button", { name: "Build environment" }),
      ).toBeDisabled();
      expect(
        screen.getByLabelText(
          "You don't have permission to create environments.",
        ),
      ).toBeInTheDocument();
    },
  );

  // Undefined: the role has not loaded yet.
  it.each(["workspace_member", "Member", undefined])(
    "opens Build environment for %s",
    async (role) => {
      const user = userEvent.setup();
      renderHome("/dashboard/simulate/environments", role);
      await user.click(
        await screen.findByRole("button", { name: "Build environment" }),
      );
      expect(await screen.findByText("Connect your agent")).toBeInTheDocument();
    },
  );

  it("names the topic an environment is built for, and leads back", () => {
    saveReturnToTopic({
      href: "/dashboard/insights/p1",
      name: "Track an order",
      environmentId: NEW_ENVIRONMENT,
      waits: true,
      filtered: false,
      units: "sessions",
    });
    renderHome("/dashboard/simulate/environments?build=1");
    expect(screen.getByTestId("return-to-topic-banner")).toHaveTextContent(
      "Build an environment for “Track an order” here.",
    );
    clearReturnToTopic();
  });

  it("has no Build environment tab", () => {
    renderHome("/dashboard/simulate/environments");
    expect(screen.queryByRole("tab", { name: "Build environment" })).toBeNull();
  });

  // ?tab=build was the old Build tab. Links and bookmarks to it now open the
  // drawer over My Environments; the drawer keeps its own build param.
  it("opens the drawer over My Environments on the old ?tab=build", async () => {
    renderHome("/dashboard/simulate/environments?tab=build");

    expect(await screen.findByText("Connect your agent")).toBeInTheDocument();
    // The open drawer hides the page behind it from the accessibility tree.
    expect(
      screen.getByRole("tab", { name: /^My environments/, hidden: true }),
    ).toHaveAttribute("aria-selected", "true");
    expect(lastSearch).toBe("?tab=my-environments&build=");
  });

  it("reopens the drawer on the way the url names", async () => {
    renderHome(
      "/dashboard/simulate/environments?tab=my-environments&build=vapi",
    );

    expect(await screen.findByText("Vapi API key")).toBeInTheDocument();
  });

  it("opens a Retell chat New build on the Retell form, on Chat", async () => {
    renderHome(
      "/dashboard/simulate/environments?tab=my-environments&build=retell&agentType=text&replaces=job-stopped",
    );

    expect(await screen.findByText("Retell API key")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Chat" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("drops the New build params when the drawer closes", async () => {
    const user = userEvent.setup();
    renderHome(
      "/dashboard/simulate/environments?tab=my-environments&build=vapi&agentType=voice&replaces=job-stopped",
    );
    await screen.findByText("Vapi API key");

    await user.click(screen.getByRole("button", { name: "Close" }));

    await waitFor(() => expect(lastSearch).not.toContain("build="));
    expect(lastSearch).not.toContain("replaces");
    expect(lastSearch).not.toContain("agentType");
  });

  it("does not open the drawer on its own on other tabs", () => {
    renderHome("/dashboard/simulate/environments?tab=my-environments");
    expect(screen.queryByText("Connect your agent")).toBeNull();
  });

  it("renders the Build environment catalog inline when empty and hides both build buttons", async () => {
    const user = userEvent.setup();
    listHarnessEnvironments.mockResolvedValue({
      ...HARNESS_ENVS,
      count: 0,
      results: [],
    });
    renderHome("/dashboard/simulate/environments?tab=my-environments");

    const fromCodeRow = await screen.findByRole("listitem", {
      name: "Build from code",
    });
    expect(fromCodeRow).toBeInTheDocument();
    expect(screen.getByText("Connect your agent")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Build from scratch" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Build environment" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Build an environment" }),
    ).toBeNull();

    await user.click(
      within(fromCodeRow).getByRole("button", { name: "Open setup" }),
    );
    expect(lastSearch).toBe("?tab=my-environments&build=from-code");
  });

  it("switches tabs and writes the choice to the url", async () => {
    const user = userEvent.setup();
    renderHome("/dashboard/simulate/environments");

    await user.click(screen.getByRole("tab", { name: "Personas" }));
    expect(lastSearch).toContain("tab=personas");
    expect(screen.getByText("persona-list-stub")).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: /^My environments/ }));
    expect(lastSearch).toContain("tab=my-environments");
    expect(await screen.findByText("Billing Chat Agent")).toBeInTheDocument();
  });

  it.each(["my-environments", "personas"])(
    "opens the Build environment drawer from the header on ?tab=%s",
    async (tab) => {
      const user = userEvent.setup();
      renderHome(`/dashboard/simulate/environments?tab=${tab}`);

      await user.click(
        await screen.findByRole("button", { name: "Build environment" }),
      );
      expect(await screen.findByText("Connect your agent")).toBeInTheDocument();
      expect(lastSearch).toBe(`?tab=${tab}&build=`);
    },
  );

  it("renders the two tabs in order", () => {
    renderHome("/dashboard/simulate/environments");

    expect(
      screen.getAllByRole("tab").map((t) => t.textContent.replace(/\d+$/, "")),
    ).toEqual(["My environments", "Personas"]);
  });

  it("tracks a Personas tab click with the personas navigation event", async () => {
    const user = userEvent.setup();
    renderHome("/dashboard/simulate/environments");

    await user.click(screen.getByRole("tab", { name: "Personas" }));
    expect(trackEvent).toHaveBeenCalledTimes(1);
    expect(trackEvent).toHaveBeenCalledWith(Events.navigationPersonasClicked, {
      [PropertyName.click]: true,
    });
  });

  it("shows the persona list when ?tab=personas", () => {
    renderHome("/dashboard/simulate/environments?tab=personas");

    expect(screen.getByRole("tab", { name: "Personas" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText("persona-list-stub")).toBeInTheDocument();
    expect(screen.queryByText("Billing Chat Agent")).toBeNull();
  });

  it("puts the persona docs link in the persona list toolbar", () => {
    renderHome("/dashboard/simulate/environments?tab=personas");

    const link = within(
      screen.getByTestId("persona-toolbar-actions"),
    ).getByRole("link", { name: "View Docs" });
    expect(link).toHaveAttribute(
      "href",
      "https://docs.futureagi.com/docs/simulation/concepts/personas",
    );
    // Only one, so the tab rail no longer carries its own.
    expect(screen.getAllByRole("link", { name: "View Docs" })).toHaveLength(1);
  });

  it("has no docs link on the My Environments tab", () => {
    renderHome("/dashboard/simulate/environments?tab=my-environments");
    expect(screen.queryByRole("link", { name: "View Docs" })).toBeNull();
  });

  it("clears the draft on mount so each visit starts clean", () => {
    useEnvironmentsStore.getState().setDraft({ kind: "repo" });
    renderHome("/dashboard/simulate/environments");
    expect(useEnvironmentsStore.getState().draft).toBeNull();
  });

  it("keeps the draft on unmount (it must survive the hop to /build)", () => {
    const { unmount } = renderHome("/dashboard/simulate/environments");
    useEnvironmentsStore.getState().setDraft({ kind: "repo" });
    unmount();
    expect(useEnvironmentsStore.getState().draft).toEqual({ kind: "repo" });
  });

  it("keeps adopted workspace envs on mount (the reset only clears the entry slice)", () => {
    useEnvironmentsStore
      .getState()
      .adoptEnvironment({ id: "env-a", name: "A" }, "2026-09-17T00:00:00Z");
    renderHome("/dashboard/simulate/environments");
    expect(
      useEnvironmentsStore.getState().workspaceEnvs["env-a"],
    ).toBeDefined();
  });

  it("renders the header and no scratch button", () => {
    renderHome("/dashboard/simulate/environments");

    expect(screen.getByText("RL Environments")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Build a simulated world for your agent, then run callers against it and read the failures.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Start from scratch")).toBeNull();
    expect(screen.queryByLabelText("Back to environments")).toBeNull();
  });

  it("shows how many environments there are on the My Environments tab", async () => {
    renderHome("/dashboard/simulate/environments");
    const tab = screen.getByRole("tab", { name: /^My environments/ });
    expect(await within(tab).findByText("1")).toBeInTheDocument();
  });

  it("opens the Catalogue inside the SideDrawer over EnvironmentsHome on ?view=worlds and clears params on close", async () => {
    const user = userEvent.setup();
    renderHome(
      "/dashboard/simulate/environments?tab=personas&view=worlds&source=open_environments",
    );

    expect(
      await screen.findByRole("heading", { name: "Catalogue" }),
    ).toBeInTheDocument();
    expect(
      document.querySelector(
        '.MuiDrawer-paper [data-catalogue-surface="drawer"]',
      ),
    ).not.toBeNull();
    expect(
      screen.getByRole("tab", { name: "Personas", hidden: true }),
    ).toHaveAttribute("aria-selected", "true");

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(lastSearch).toBe("?tab=personas");
    expect(screen.getByRole("tab", { name: "Personas" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("locks Build environment and blocks opening the build drawer for Viewers", async () => {
    const user = userEvent.setup();
    renderHome(
      "/dashboard/simulate/environments?tab=my-environments",
      "Viewer",
    );

    const buildButton = await screen.findByRole("button", {
      name: "Build environment",
    });
    expect(buildButton).toBeDisabled();
    await user.hover(buildButton.parentElement);
    expect(
      await screen.findByText(WORKSPACE_COPY.viewer.create),
    ).toBeInTheDocument();
    expect(screen.queryByText("Connect your agent")).toBeNull();
  });

  it("does not open the build drawer via ?tab=build for Viewers", async () => {
    renderHome("/dashboard/simulate/environments?tab=build", "Viewer");

    await screen.findByText("Billing Chat Agent");
    expect(screen.queryByText("Connect your agent")).toBeNull();
  });
});
