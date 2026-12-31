import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { useNavigate } from "react-router-dom";

import { FIX_RUN_FIXTURES } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import type { AgentFixRunApi } from "src/generated/api-contracts/api.schemas";

const BOOKING = {
  id: "env-booking",
  name: "Booking line",
  agent_type: "voice",
};
const RETURNS = { id: "env-returns", name: "Returns line", agent_type: "chat" };
// An environment with epochs, none of them on the page: older than every one.
const ARCHIVE = { id: "env-archive", name: "Archive line", agent_type: "chat" };

const inEnv = (
  fix: AgentFixRunApi,
  env: typeof BOOKING,
  id: string,
): AgentFixRunApi => ({
  ...fix,
  id,
  environment_id: env.id,
  environment: {
    ...(fix.environment ?? { version: 1, default_agent_version_id: "ver-1" }),
    name: env.name,
  },
});

// Newest first, as the server lists them: two environments, interleaved.
const ready = FIX_RUN_FIXTURES.find(
  (f: AgentFixRunApi) => f.state === "ready",
)!;
const ALL = [
  inEnv(ready, BOOKING, "fix-b2"),
  inEnv(ready, RETURNS, "fix-r1"),
  inEnv(ready, BOOKING, "fix-b1"),
] as AgentFixRunApi[];

// The server, as the page reads it: `asked` records each read's parameters.
let served: AgentFixRunApi[];
// The environments with epochs the list names, whatever page or filter it is on.
let menu: (typeof BOOKING)[];
// A list that has just changed its filter has no data yet, so names no environment.
let menuLostOnFilter: boolean;
let listError: Error | null = null;
const refetchMock = vi.fn();
const asked: { envId: string; search: string }[] = [];
vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useWorkspaceFixRuns: ({ envId = "", search = "" }) => {
    asked.push({ envId, search });
    const fixes = listError
      ? []
      : served.filter(
          (f) =>
            (!envId || f.environment_id === envId) &&
            (!search ||
              f.environment?.name.toLowerCase().includes(search.toLowerCase())),
        );
    const environmentCounts: Record<string, number> = {};
    fixes.forEach((f) => {
      environmentCounts[f.environment_id] =
        (environmentCounts[f.environment_id] ?? 0) + 1;
    });
    return {
      fixes,
      count: fixes.length,
      environmentCounts,
      environments: menuLostOnFilter && envId ? [] : menu,
      isLoading: false,
      isFetching: false,
      error: listError,
      refetch: refetchMock,
    };
  },
}));

// The test setup lets everyone run; here the role decides.
vi.unmock("src/sections/simulate/environments/hooks/useSimulationAccess");

// The drawers have their own reads; the page only opens them.
vi.mock("../NewEpochDrawer", () => ({
  default: ({ open }: { open: boolean }) =>
    open ? <p>New epoch drawer</p> : null,
}));
vi.mock(
  "src/sections/simulate/environments/workspace/improvements/VerifyChangeDrawer",
  () => ({
    default: ({ open }: { open: boolean }) =>
      open ? <p>Verify change drawer</p> : null,
  }),
);

const { default: EpochsPage } = await import("../EpochsPage");

const PAGE = "/dashboard/simulate/improvements";

// test-utils adds the router and theme; the page reads environments through
// React Query.
// A link from outside the page, as the navbar's Epochs item is.
function NavbarEpochs() {
  const navigate = useNavigate();
  return <button onClick={() => navigate(PAGE)}>Navbar Epochs</button>;
}

function show(role?: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Providers = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <AuthContext.Provider value={{ authenticated: true, role } as never}>
        {children}
      </AuthContext.Provider>
    </QueryClientProvider>
  );
  return render(
    <Providers>
      <NavbarEpochs />
      <EpochsPage />
    </Providers>,
  );
}

const rowIds = () =>
  screen
    .queryAllByTestId(/^epoch-fix-/)
    .map((row) => row.getAttribute("data-testid")?.replace("epoch-", ""));

describe("EpochsPage", () => {
  beforeEach(() => {
    served = ALL;
    menu = [BOOKING, RETURNS];
    menuLostOnFilter = false;
    listError = null;
    refetchMock.mockReset();
    window.history.replaceState(null, "", PAGE);
    asked.length = 0;
  });

  it.each(["workspace_viewer", "Viewer"])(
    "keeps New epoch and Verify a change off for %s, with the reason",
    (role) => {
      show(role);
      expect(screen.getByRole("button", { name: "New epoch" })).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Verify a change" }),
      ).toBeDisabled();
      expect(
        screen.getByLabelText("You don't have permission to start epochs."),
      ).toBeInTheDocument();
      expect(
        screen.getByLabelText("You don't have permission to verify changes."),
      ).toBeInTheDocument();
      expect(rowIds()).toEqual(["fix-b2", "fix-b1", "fix-r1"]);
    },
  );

  // Undefined: the role has not loaded yet.
  it.each(["workspace_member", "Member", undefined])(
    "opens New epoch for %s",
    async (role) => {
      const user = userEvent.setup();
      show(role);
      await user.click(screen.getByRole("button", { name: "New epoch" }));
      expect(screen.getByText("New epoch drawer")).toBeInTheDocument();
    },
  );

  it("groups the workspace's epochs under their environments, newest group first", () => {
    show();

    expect(
      screen.getByRole("columnheader", { name: "Pull request" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "Hand-off" })).toBeNull();
    const booking = screen.getByTestId(`epoch-group-${BOOKING.id}`);
    const returns = screen.getByTestId(`epoch-group-${RETURNS.id}`);
    expect(within(booking).getByText("Booking line")).toBeInTheDocument();
    expect(within(booking).getByText("· 2 epochs")).toBeInTheDocument();
    expect(within(returns).getByText("· 1 epoch")).toBeInTheDocument();
    // Booking's epochs sit together under its header, though Returns' epoch is
    // between them by date.
    expect(rowIds()).toEqual(["fix-b2", "fix-b1", "fix-r1"]);
    expect(
      booking.compareDocumentPosition(returns) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(asked.at(-1)).toEqual({ envId: "", search: "" });
  });

  it("folds a group, and lists without groups when asked", async () => {
    const user = userEvent.setup();
    show();

    await user.click(screen.getByTestId(`epoch-group-${BOOKING.id}`));
    expect(rowIds()).toEqual(["fix-r1"]);

    await user.click(screen.getByRole("combobox", { name: "Group by" }));
    await user.click(screen.getByRole("option", { name: "No grouping" }));
    expect(screen.queryByTestId(/^epoch-group-/)).toBeNull();
    expect(rowIds()).toEqual(["fix-b2", "fix-r1", "fix-b1"]);
  });

  it("narrows to one environment from the environment menu", async () => {
    const user = userEvent.setup();
    show();

    await user.click(screen.getByRole("combobox", { name: "Environment" }));
    await user.click(
      await screen.findByRole("option", { name: "Returns line" }),
    );

    expect(asked.at(-1)?.envId).toBe(RETURNS.id);
    expect(screen.queryByTestId(`epoch-group-${BOOKING.id}`)).toBeNull();
    expect(rowIds()).toEqual(["fix-r1"]);
  });

  it("offers every environment the list names, past the ones on the page", async () => {
    const user = userEvent.setup();
    menu = [BOOKING, RETURNS, ARCHIVE];
    show();

    await user.click(screen.getByRole("combobox", { name: "Environment" }));
    expect(
      (await screen.findAllByRole("option")).map((o) => o.textContent),
    ).toEqual([
      "All environments",
      "Booking line",
      "Returns line",
      "Archive line",
    ]);
  });

  it("keeps naming the chosen environment while the list loads its epochs", async () => {
    const user = userEvent.setup();
    menuLostOnFilter = true;
    show();

    await user.click(screen.getByRole("combobox", { name: "Environment" }));
    await user.click(
      await screen.findByRole("option", { name: "Returns line" }),
    );

    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("Returns line");
  });

  it("keeps the environment and grouping it shows in the URL", async () => {
    const user = userEvent.setup();
    show();

    await user.click(screen.getByRole("combobox", { name: "Environment" }));
    await user.click(
      await screen.findByRole("option", { name: "Returns line" }),
    );
    await user.click(screen.getByRole("combobox", { name: "Group by" }));
    await user.click(screen.getByRole("option", { name: "No grouping" }));

    expect(window.location.search).toBe(
      `?environment=${RETURNS.id}&group=none`,
    );
  });

  it("opens as the URL left it", () => {
    window.history.replaceState(
      null,
      "",
      `${PAGE}?environment=${RETURNS.id}&group=none`,
    );
    show();

    expect(asked.at(-1)?.envId).toBe(RETURNS.id);
    expect(rowIds()).toEqual(["fix-r1"]);
    expect(screen.queryByTestId(/^epoch-group-/)).toBeNull();
  });

  it("hands the epoch it opens the page to come back to, as it is", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", `${PAGE}?environment=${BOOKING.id}`);
    show();

    await user.click(
      within(screen.getByTestId("epoch-fix-b2")).getByRole("link", {
        name: `Epoch ${ready.number}`,
      }),
    );

    expect(window.history.state.usr.backTo).toBe(
      `${PAGE}?environment=${BOOKING.id}`,
    );
  });

  it("hands the page back when the row, not its link, is clicked", async () => {
    const user = userEvent.setup();
    show();

    await user.click(screen.getByTestId("epoch-fix-r1"));
    expect(window.history.state.usr.backTo).toBe(PAGE);
  });

  it("searches on the server by what is typed", async () => {
    const user = userEvent.setup();
    show();

    await user.type(
      screen.getByRole("textbox", { name: "Search by environment or agent" }),
      "booking",
    );

    await waitFor(() => expect(asked.at(-1)?.search).toBe("booking"));
    expect(rowIds()).toEqual(["fix-b2", "fix-b1"]);
  });

  it("clears the search box when the URL's search is cleared from outside", async () => {
    const user = userEvent.setup();
    show();
    const box = screen.getByRole("textbox", {
      name: "Search by environment or agent",
    });

    await user.type(box, "booking");
    await waitFor(() => expect(window.location.search).toBe("?search=booking"));
    await user.click(screen.getByRole("button", { name: "Navbar Epochs" }));

    await waitFor(() => expect(box).toHaveValue(""));
    // The stale search is not written back to the URL once it settles.
    await new Promise((resolve) => setTimeout(resolve, 600));
    expect(window.location.search).toBe("");
    expect(asked.at(-1)?.search).toBe("");
  });

  it("links each epoch to its page in its environment", () => {
    show();

    expect(
      within(screen.getByTestId("epoch-fix-b2")).getByRole("link", {
        name: `Epoch ${ready.number}`,
      }),
    ).toHaveAttribute(
      "href",
      `/dashboard/simulate/environments/${BOOKING.id}/improvements/fix-b2`,
    );
    expect(
      within(screen.getByTestId(`epoch-group-${RETURNS.id}`)).getByRole(
        "link",
        {
          name: "Returns line",
        },
      ),
    ).toHaveAttribute(
      "href",
      `/dashboard/simulate/environments/${RETURNS.id}?tab=improvements`,
    );
  });

  it("says how to start one when the workspace has none", () => {
    served = [];
    show();

    expect(
      screen.getByText("No epochs yet. Start one with New epoch."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId(/^epoch-group-/)).toBeNull();
  });

  it("opens the New epoch drawer", async () => {
    const user = userEvent.setup();
    show();

    await user.click(screen.getByRole("button", { name: "New epoch" }));
    expect(screen.getByText("New epoch drawer")).toBeInTheDocument();
  });

  it("opens the Verify a change drawer", async () => {
    const user = userEvent.setup();
    show();

    await user.click(screen.getByRole("button", { name: "Verify a change" }));
    expect(screen.getByText("Verify change drawer")).toBeInTheDocument();
  });

  it("renders the DS ErrorState with a working Retry button when loading fails", async () => {
    const user = userEvent.setup();
    listError = new Error("HTTP 500");
    show();

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load epochs");
    await user.click(screen.getByRole("button", { name: /Retry/i }));
    expect(refetchMock).toHaveBeenCalledTimes(1);
  });

  it("shows queue rank next to Queued in EpochsTable", () => {
    const queued = FIX_RUN_FIXTURES.find(
      (f: AgentFixRunApi) => f.id === "fix-queued",
    )!;
    served = [
      {
        ...inEnv(queued, BOOKING, "fix-q1"),
        queue: {
          position: 2,
          ahead: 1,
          reason: "platform_capacity",
          estimated_wait_seconds: 180,
        },
      },
    ];
    show();

    expect(screen.getByTestId("epoch-queue-position-fix-q1")).toHaveTextContent(
      "· #2",
    );
  });

  it("locks both Verify a change and New epoch with ViewerLock for Viewers", async () => {
    const user = userEvent.setup();
    show("Viewer");

    const verifyButton = screen.getByRole("button", {
      name: "Verify a change",
    });
    const newEpochButton = screen.getByRole("button", { name: "New epoch" });
    expect(verifyButton).toBeDisabled();
    expect(newEpochButton).toBeDisabled();

    await user.hover(verifyButton.parentElement!);
    expect(
      await screen.findByText("You don't have permission to verify changes."),
    ).toBeInTheDocument();

    await user.hover(newEpochButton.parentElement!);
    expect(
      await screen.findByText("You don't have permission to start epochs."),
    ).toBeInTheDocument();

    expect(screen.queryByText("Verify change drawer")).toBeNull();
    expect(screen.queryByText("New epoch drawer")).toBeNull();
  });
});
