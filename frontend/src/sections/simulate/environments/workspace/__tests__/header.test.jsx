import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import WorkspaceHeader from "../WorkspaceHeader";
import LivePill from "../LivePill";
import EnvVersionPin from "../EnvVersionPin";
import VersionBar from "../VersionBar";
import { WORKSPACE_COPY } from "../workspace.constants";

// The versions query is stubbed: each test sets the response it wants here,
// or "loading" / "error" / "disabled" for those states. "disabled" is the
// server switching versioning off after the page loaded: the last answer is
// still cached, but the refetch failed with versioning_disabled.
const versionsResponse = { current: undefined };
// What a move of the default answers: "pending", { error } or { versions } (the
// list the server returns, which the stubbed versions query then serves).
const moveAnswer = { current: undefined };
// The unsaved changes (drafts) query, stubbed the same way.
const draftsResponse = { current: undefined };
const moveCalls = [];
const refreshCalls = [];
vi.mock("src/api/simulate-environments/versions", async () => {
  const actual = await vi.importActual(
    "src/api/simulate-environments/versions",
  );
  const { useState } = await import("react");
  return {
    ...actual,
    useMoveDefault: vi.fn(() => {
      const [status, setStatus] = useState({});
      return {
        isPending: Boolean(status.pending),
        isError: Boolean(status.error),
        error: status.error || null,
        reset: () => setStatus({}),
        mutate: (variables, { onSettled } = {}) => {
          moveCalls.push(variables);
          const answer = moveAnswer.current;
          if (answer === "pending") {
            setStatus({ pending: true });
            return;
          }
          if (answer?.versions) versionsResponse.current = answer.versions;
          setStatus(answer?.error ? { error: answer.error } : {});
          onSettled?.();
        },
      };
    }),
    useDrafts: vi.fn(() => ({ data: draftsResponse.current })),
    useRefreshWhenChecked: vi.fn((envId, versions) =>
      refreshCalls.push({ envId, versions }),
    ),
    useEnvironmentVersions: vi.fn((envId, { enabled } = {}) => {
      const answer = versionsResponse.current;
      if (!enabled || !answer) return { data: undefined, isSuccess: false };
      if (answer === "loading")
        return { data: undefined, isLoading: true, isSuccess: false };
      if (answer === "error")
        return { data: undefined, isError: true, isSuccess: false };
      if (answer.refreshFailed) {
        // An earlier answer is cached; the latest refresh failed.
        return {
          data: actual.toVersions(answer.refreshFailed),
          isError: true,
          isSuccess: false,
          error: { statusCode: 500 },
        };
      }
      if (answer === "disabled") {
        return {
          data: actual.toVersions({ agent: [], environment: [], suite: [] }),
          isError: true,
          isSuccess: false,
          error: { statusCode: 404, error: "versioning_disabled" },
        };
      }
      return { data: actual.toVersions(answer), isSuccess: true };
    }),
  };
});

vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: () => ({ data: undefined }),
}));

const ENV = {
  id: "env-1",
  name: "Refund Copilot",
  tagline: "Handles refund conversations",
  surface: "voice",
  buildStatus: "ready",
};
const VERSIONED_ENV = {
  ...ENV,
  versioning: { enabled: true, nudges_enabled: false },
};

const item = (overrides) => ({
  id: overrides.id,
  label: overrides.label,
  status: "active",
  is_default: false,
  created_at: "2026-10-15T10:00:00Z",
  created_by: null,
  origin: "backfill",
  summary: "",
  hash: null,
  parent_id: null,
  ...overrides,
});
const VERSIONS = {
  agent: [item({ id: "a1", label: "v4", is_default: true })],
  environment: [
    item({
      id: "e2",
      label: "v2",
      is_default: true,
      summary: "1 tool added",
      created_by: { id: "u1", name: "Asha" },
    }),
    item({ id: "e1", label: "v1", summary: "First version" }),
  ],
  suite: [
    item({ id: "s3", label: "v3", is_default: true, scenario_count: 12 }),
  ],
};

// WorkspaceHeader now uses a react-query mutation (§2 delete), so wrap in a client.
const withRouter = (ui) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter>{ui}</MemoryRouter>
  </QueryClientProvider>
);

describe("LivePill", () => {
  it("shows Ready for a ready environment", () => {
    render(<LivePill env={{ buildStatus: "ready" }} />);
    expect(screen.getByText("Ready")).toBeInTheDocument();
    expect(screen.queryByText("Building")).toBeNull();
  });

  it("shows Building while the environment is still deriving", () => {
    render(<LivePill env={{ buildStatus: "building" }} />);
    expect(screen.getByText("Building")).toBeInTheDocument();
    expect(screen.queryByText("Ready")).toBeNull();
  });

  it("honours an explicit building override", () => {
    render(<LivePill env={{ buildStatus: "ready" }} building />);
    expect(screen.getByText("Building")).toBeInTheDocument();
  });

  it("shows a static Build stopped for a terminal-failed build (not Building/Ready)", () => {
    render(<LivePill env={{ buildStatus: "failed" }} />);
    expect(screen.getByText("Build stopped")).toBeInTheDocument();
    expect(screen.queryByText("Ready")).toBeNull();
    expect(screen.queryByText("Building")).toBeNull();
  });

  it.each([
    [{ buildStatus: "building", status: "finalizing" }, "Finalizing"],
    [{ buildStatus: "building", status: "cancelling" }, "Cancelling"],
    [{ buildStatus: "failed", status: "cancelled" }, "Build stopped"],
    [{ buildStatus: "building", status: "reading" }, "Reading the agent"],
    [{ buildStatus: "building", status: "reading_sources" }, "Reading sources"],
    [
      { buildStatus: "building", status: "applying_sources" },
      "Applying changes",
    ],
    [{ buildStatus: "building", status: "adding_sources" }, "Adding sources"],
    [{ buildStatus: "building", status: "source_failed" }, "Source failed"],
    [{ buildStatus: "building", status: "needs_review" }, "Needs review"],
    [{ buildStatus: "building", status: "parked" }, "Paused"],
    [{ buildStatus: "building", status: "expired" }, "Expired"],
    [{ buildStatus: "building", status: "needs_changes" }, "Can't approve"],
    [
      {
        buildStatus: "building",
        status: "cancelled",
        statusLabel: "Cancelled",
      },
      "Cancelled",
    ],
  ])("labels %o as %s, not Building or Failed", (env, label) => {
    render(<LivePill env={env} />);
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.queryByText("Building")).toBeNull();
    expect(screen.queryByText("Failed")).toBeNull();
  });

  it("never shows Awaiting approval when status is reading_sources or source_failed even if awaitingApproval is true", () => {
    const { rerender } = render(
      <LivePill
        env={{
          buildStatus: "building",
          status: "reading_sources",
          awaitingApproval: true,
        }}
      />,
    );
    expect(screen.getByText("Reading sources")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting approval")).toBeNull();

    rerender(
      <LivePill
        env={{
          buildStatus: "building",
          status: "applying_sources",
          awaitingApproval: true,
        }}
      />,
    );
    expect(screen.getByText("Applying changes")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting approval")).toBeNull();

    rerender(
      <LivePill
        env={{
          buildStatus: "building",
          status: "source_failed",
          awaitingApproval: true,
        }}
      />,
    );
    expect(screen.getByText("Source failed")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
  });
});

describe("EnvVersionPin", () => {
  afterEach(() => {
    versionsResponse.current = undefined;
    moveAnswer.current = undefined;
    moveCalls.length = 0;
  });

  it("renders nothing while versioning is off", () => {
    versionsResponse.current = VERSIONS;
    const { container } = render(<EnvVersionPin env={ENV} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing when the server has switched versioning off", () => {
    versionsResponse.current = "disabled";
    const { container } = render(<EnvVersionPin env={VERSIONED_ENV} />);
    expect(container).toBeEmptyDOMElement();
  });

  it.each(["loading", "error"])(
    "renders nothing while the versions are %s",
    (answer) => {
      versionsResponse.current = answer;
      const { container } = render(<EnvVersionPin env={VERSIONED_ENV} />);
      expect(container).toBeEmptyDOMElement();
    },
  );

  it("keeps showing the default when a refresh fails after an answer", () => {
    versionsResponse.current = { refreshFailed: VERSIONS };
    render(<EnvVersionPin env={VERSIONED_ENV} />);
    expect(screen.getByRole("button", { name: /env v2/ })).toBeInTheDocument();
  });

  it("names an unnumbered default version", () => {
    versionsResponse.current = {
      ...VERSIONS,
      environment: [item({ id: "e9", label: null, is_default: true })],
    };
    render(<EnvVersionPin env={VERSIONED_ENV} />);
    expect(
      screen.getByRole("button", { name: "env Unnumbered version" }),
    ).toBeInTheDocument();
  });

  it("explains the draft row and opens the review from it", async () => {
    const user = userEvent.setup();
    const onReview = vi.fn();
    versionsResponse.current = {
      ...VERSIONS,
      environment: [
        ...VERSIONS.environment,
        item({ id: "e3", label: null, status: "draft" }),
      ],
    };
    render(<EnvVersionPin env={VERSIONED_ENV} onReview={onReview} />);
    await user.click(screen.getByRole("button", { name: /env v2/ }));
    expect(screen.getByText(WORKSPACE_COPY.pin.draftNote)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Review and save" }));
    expect(onReview).toHaveBeenCalledTimes(1);
  });

  it("opens from the keyboard and returns focus to the pin on close", async () => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    render(<EnvVersionPin env={VERSIONED_ENV} />);
    const trigger = screen.getByRole("button", { name: /env v2/i });

    trigger.focus();
    await user.keyboard("{Enter}");
    expect(
      screen.getByRole("dialog", { name: "Environment versions" }),
    ).toBeInTheDocument();

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(trigger).toHaveFocus();

    await user.keyboard(" ");
    expect(
      screen.getByRole("dialog", { name: "Environment versions" }),
    ).toBeInTheDocument();
  });

  it("renders nothing when the environment has no versions yet", () => {
    versionsResponse.current = { agent: [], environment: [], suite: [] };
    const { container } = render(<EnvVersionPin env={VERSIONED_ENV} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("names the default version and lists every version", async () => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    render(<EnvVersionPin env={VERSIONED_ENV} />);

    await user.click(screen.getByRole("button", { name: /env v2/i }));

    expect(screen.getByText("Environment versions")).toBeInTheDocument();
    const items = screen.getAllByTestId("env-version-item");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("v2");
    expect(items[0]).toHaveTextContent("default");
    expect(items[0]).toHaveTextContent("1 tool added");
    expect(items[0]).toHaveTextContent("by Asha");
    expect(items[1]).toHaveTextContent("v1");
    expect(items[1]).not.toHaveTextContent(/\bdefault\b/);
    expect(
      screen.getByText(/You can roll back to another one/),
    ).toBeInTheDocument();
  });

  const openPin = async (user) => {
    render(<EnvVersionPin env={VERSIONED_ENV} />);
    await user.click(screen.getByRole("button", { name: /env v2/i }));
  };
  const rollBackToV1 = async (user) => {
    await openPin(user);
    await user.click(screen.getByRole("button", { name: "Roll back to v1" }));
  };
  const confirmButton = () =>
    screen.getByRole("button", {
      name: /^(Roll back|Rolling back…)$/,
    });

  it("checks against the default shown when the roll back was opened", async () => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    const { rerender } = render(<EnvVersionPin env={VERSIONED_ENV} />);
    await user.click(screen.getByRole("button", { name: /env v2/i }));
    await user.click(screen.getByRole("button", { name: "Roll back to v1" }));
    // A refresh moves the default while the dialog is open.
    versionsResponse.current = {
      ...VERSIONS,
      environment: [
        item({ id: "e3", label: "v3", is_default: true }),
        { ...VERSIONS.environment[0], is_default: false },
        VERSIONS.environment[1],
      ],
    };
    rerender(<EnvVersionPin env={VERSIONED_ENV} />);
    await user.click(confirmButton());
    expect(moveCalls).toEqual([
      { piece: "environment", versionId: "e1", expectedDefaultId: "e2" },
    ]);
  });

  it("opens the full history from the list", async () => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    const onHistory = vi.fn();
    render(<EnvVersionPin env={VERSIONED_ENV} onHistory={onHistory} />);
    await user.click(screen.getByRole("button", { name: /env v2/i }));
    await user.click(screen.getByRole("button", { name: "See full history" }));
    expect(onHistory).toHaveBeenCalled();
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Environment versions" }),
      ).toBeNull(),
    );
  });

  it("offers a move only on active versions that aren't the default", async () => {
    const user = userEvent.setup();
    versionsResponse.current = {
      ...VERSIONS,
      environment: [
        item({ id: "e3", label: "v3" }),
        ...VERSIONS.environment,
        item({ id: "e4", label: "v4", status: "draft" }),
      ],
    };
    await openPin(user);

    const items = screen.getAllByTestId("env-version-item");
    // Every version but the default reads as a roll back, as in the design.
    expect(
      within(items[0]).getByRole("button", { name: "Roll back to v3" }),
    ).toBeInTheDocument();
    expect(within(items[1]).queryByRole("button")).toBeNull();
    expect(
      within(items[2]).getByRole("button", { name: "Roll back to v1" }),
    ).toBeInTheDocument();
    expect(within(items[3]).queryByRole("button")).toBeNull();
  });

  it("asks first, then makes the version the default against the default shown", async () => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    moveAnswer.current = {
      versions: {
        ...VERSIONS,
        environment: [
          { ...VERSIONS.environment[0], is_default: false },
          { ...VERSIONS.environment[1], is_default: true },
        ],
      },
    };
    await rollBackToV1(user);

    const confirm = screen.getByRole("dialog", {
      name: "Roll back to environment v1?",
    });
    expect(confirm).toHaveTextContent(
      "New runs use it. If this combination hasn't run before, the next run prepares it first.",
    );
    expect(moveCalls).toEqual([]);

    await user.click(confirmButton());

    expect(moveCalls).toEqual([
      { piece: "environment", versionId: "e1", expectedDefaultId: "e2" },
    ]);
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", {
          name: "Roll back to environment v1?",
        }),
      ).toBeNull(),
    );
    const items = screen.getAllByTestId("env-version-item");
    expect(items[1]).toHaveTextContent("default");
    expect(within(items[1]).queryByRole("button")).toBeNull();
    // The pin under the open list names the new default.
    expect(
      screen.getByRole("button", { name: "env v1", hidden: true }),
    ).toBeInTheDocument();
  });

  it("does nothing when the confirmation is cancelled", async () => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    await rollBackToV1(user);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", {
          name: "Roll back to environment v1?",
        }),
      ).toBeNull(),
    );
    expect(moveCalls).toEqual([]);
  });

  it("keeps the confirmation open and busy while the move is pending", async () => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    moveAnswer.current = "pending";
    await rollBackToV1(user);
    await user.click(confirmButton());

    expect(
      screen.getByRole("dialog", { name: "Roll back to environment v1?" }),
    ).toBeInTheDocument();
    expect(confirmButton()).toHaveTextContent("Rolling back…");
    expect(confirmButton()).toBeDisabled();
    // Cancel and the close X are visibly off too, not just ignored.
    const dialog = screen.getByRole("dialog", {
      name: "Roll back to environment v1?",
    });
    const buttons = within(dialog).getAllByRole("button");
    expect(buttons).toHaveLength(3);
    for (const button of buttons) {
      expect(button).toBeDisabled();
    }
  });

  it.each([
    [
      "the default moved since the list was opened",
      {
        statusCode: 409,
        error: "version_conflict",
        message: "The default changed to v3 since you opened this; pick again",
        piece: "environment",
      },
      "The default changed to v3 since you opened this; pick again",
    ],
    [
      "the combination isn't prepared",
      {
        statusCode: 422,
        error: "rollback_unavailable",
        message: "This combination hasn't been prepared yet",
        piece: "environment",
      },
      "This combination hasn't been prepared yet",
    ],
    [
      "the environment is being built or extended",
      {
        statusCode: 409,
        error: "environment_busy",
        message:
          "The environment is being built or extended; try again when it finishes",
      },
      "The environment is being built or extended; try again when it finishes",
    ],
    [
      "the server gives no reason",
      { statusCode: 500 },
      "Couldn't change the default. Try again in a moment.",
    ],
  ])("says why in the list when %s", async (_, error, text) => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    moveAnswer.current = { error };
    await rollBackToV1(user);
    await user.click(confirmButton());

    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", {
          name: "Roll back to environment v1?",
        }),
      ).toBeNull(),
    );
    const list = screen.getByRole("dialog", { name: "Environment versions" });
    expect(within(list).getByRole("alert")).toHaveTextContent(text);
    expect(screen.getAllByTestId("env-version-item")[0]).toHaveTextContent(
      "default",
    );
  });

  it("announces the list it opens, marks a draft and leaves out a discarded version", async () => {
    const user = userEvent.setup();
    versionsResponse.current = {
      ...VERSIONS,
      environment: [
        ...VERSIONS.environment,
        item({ id: "ed", label: null, status: "draft" }),
        item({ id: "ex", label: "v9", status: "discarded" }),
      ],
    };
    render(<EnvVersionPin env={VERSIONED_ENV} />);
    const trigger = screen.getByRole("button", { name: /env v2/i });
    expect(trigger).toHaveAttribute("aria-haspopup", "dialog");
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    await user.click(trigger);

    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByRole("dialog", { name: "Environment versions" }),
    ).toBeInTheDocument();
    const items = screen.getAllByTestId("env-version-item");
    expect(items[2]).toHaveTextContent("Unnumbered version");
    expect(items[2]).toHaveTextContent("draft");
    expect(items).toHaveLength(3);
  });
});

describe("WorkspaceHeader", () => {
  afterEach(() => {
    versionsResponse.current = undefined;
  });

  const baseProps = {
    env: ENV,
    envState: { scenarios: [1, 2, 3], evals: [{ id: "e1" }] },
    canRun: true,
    runBlockedReason: "",
    onFork: vi.fn(),
  };

  it("leaves trials to the run plan where runs open it", () => {
    const { unmount } = render(withRouter(<WorkspaceHeader {...baseProps} />));
    expect(screen.getByText(/Repeats: 1/)).toBeInTheDocument();
    unmount();
    render(withRouter(<WorkspaceHeader {...baseProps} trialsInPlan />));
    expect(screen.queryByText(/Repeats/)).toBeNull();
  });

  it("hides the overflow menu when locked", () => {
    render(withRouter(<WorkspaceHeader {...baseProps} locked />));
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
  });

  it("shows Cancel build (by Run simulation) only while the env is building", () => {
    render(withRouter(<WorkspaceHeader {...baseProps} />));
    expect(screen.queryByRole("button", { name: /Cancel build/ })).toBeNull();

    render(
      withRouter(
        <WorkspaceHeader
          {...baseProps}
          env={{ ...ENV, buildStatus: "building" }}
          canRun={false}
          locked
        />,
      ),
    );
    expect(
      screen.getByRole("button", { name: /Cancel build/ }),
    ).toBeInTheDocument();
  });

  it("hides Cancel build once a cancel is in flight", () => {
    render(
      withRouter(
        <WorkspaceHeader
          {...baseProps}
          env={{ ...ENV, buildStatus: "building", status: "cancelling" }}
          canRun={false}
          locked
        />,
      ),
    );
    expect(screen.queryByRole("button", { name: /Cancel build/ })).toBeNull();
  });

  it("shows no version pin while versioning is off", () => {
    versionsResponse.current = VERSIONS;
    render(withRouter(<WorkspaceHeader {...baseProps} />));
    expect(screen.queryByText(/env v2/i)).toBeNull();
  });

  it("shows the default environment version when versioning is on", () => {
    versionsResponse.current = VERSIONS;
    render(withRouter(<WorkspaceHeader {...baseProps} env={VERSIONED_ENV} />));
    expect(screen.getByRole("button", { name: /env v2/i })).toBeInTheDocument();
  });

  it("shows the rename pencil for a backend-backed env and opens the dialog", async () => {
    const user = userEvent.setup();
    render(withRouter(<WorkspaceHeader {...baseProps} backed />));

    const pencil = screen.getByRole("button", { name: "Rename environment" });
    expect(pencil).toBeInTheDocument();
    await user.click(pencil);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("hides the rename pencil for a non-backed env (no §8 row to PATCH)", () => {
    render(withRouter(<WorkspaceHeader {...baseProps} />));
    expect(
      screen.queryByRole("button", { name: "Rename environment" }),
    ).toBeNull();
  });

  it("hides the rename pencil when locked", () => {
    render(withRouter(<WorkspaceHeader {...baseProps} backed locked />));
    expect(
      screen.queryByRole("button", { name: "Rename environment" }),
    ).toBeNull();
  });

  it("offers Delete in the overflow for a backend-backed env and opens the confirm", async () => {
    const user = userEvent.setup();
    render(withRouter(<WorkspaceHeader {...baseProps} backed />));

    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(
      screen.getByRole("menuitem", { name: /Delete environment/ }),
    );
    expect(screen.getByText("Delete environment?")).toBeInTheDocument();
  });

  it("hides the overflow menu for a non-backed env (Delete absent, Fork disabled → no empty menu)", () => {
    // A non-backed env has nothing to delete on the server and Fork is currently
    // commented out, so the kebab must not render (opening an empty menu).
    render(withRouter(<WorkspaceHeader {...baseProps} />));
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
  });

  // Fork is temporarily commented out in ForkMenu — re-enable this with it.
  it.skip("forks from the overflow menu when unlocked", async () => {
    const user = userEvent.setup();
    const onFork = vi.fn();
    render(
      withRouter(
        <WorkspaceHeader {...baseProps} onFork={onFork} locked={false} />,
      ),
    );

    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(
      screen.getByRole("menuitem", { name: /Fork environment/ }),
    );
    expect(onFork).toHaveBeenCalledTimes(1);
  });

  it("starts a run-all (no ids) from Run here, with no config dialog", async () => {
    const user = userEvent.setup();
    const onStartRun = vi.fn();
    render(
      withRouter(
        <WorkspaceHeader {...baseProps} canRun onStartRun={onStartRun} />,
      ),
    );

    await user.click(screen.getByRole("button", { name: "Run simulation" }));
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(onStartRun).toHaveBeenCalledWith(undefined, 1);
  });

  it("runs with the repeats picked in the header dropdown", async () => {
    const user = userEvent.setup();
    const onStartRun = vi.fn();
    render(
      withRouter(
        <WorkspaceHeader {...baseProps} canRun onStartRun={onStartRun} />,
      ),
    );

    await user.click(screen.getByText(/^Repeats:/));
    await user.click(screen.getByText("3×"));
    await user.click(screen.getByRole("button", { name: "Run simulation" }));
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));
    expect(onStartRun).toHaveBeenCalledWith(undefined, 3);
  });

  it("counts scenarios from the server count, not the seeded client list", async () => {
    const user = userEvent.setup();
    render(
      withRouter(<WorkspaceHeader {...baseProps} canRun scenarioCount={7} />),
    );

    await user.click(screen.getByText(/^Repeats:/));
    expect(
      screen.getByText(/7 scenarios × 1 repeat = 7 runs/),
    ).toBeInTheDocument();
  });

  it("hides the header Run + Repeats while a scenario selection is active", () => {
    render(
      withRouter(<WorkspaceHeader {...baseProps} canRun selectionActive />),
    );
    expect(screen.queryByRole("button", { name: "Run simulation" })).toBeNull();
    // The Repeats button's accessible name is its tooltip, so match its text.
    expect(screen.queryByText(/^Repeats:/)).toBeNull();
  });

  it("shows RL training behind the RL gate, yielding to the selection bar", () => {
    const rlButton = () =>
      screen.queryByRole("button", { name: "RL training" });
    const { rerender } = render(withRouter(<WorkspaceHeader {...baseProps} />));
    expect(rlButton()).toBeNull();
    rerender(withRouter(<WorkspaceHeader {...baseProps} rlTraining />));
    expect(rlButton()).toBeInTheDocument();
    rerender(
      withRouter(<WorkspaceHeader {...baseProps} rlTraining selectionActive />),
    );
    expect(rlButton()).toBeNull();
  });

  it("disables Run simulation with a reason tooltip when the env cannot run", async () => {
    const user = userEvent.setup();
    const reason = "Add scenarios on the Scenarios tab";
    render(
      withRouter(
        <WorkspaceHeader
          {...baseProps}
          canRun={false}
          runBlockedReason={reason}
        />,
      ),
    );

    const btn = screen.getByRole("button", { name: "Run simulation" });
    expect(btn).toBeDisabled();
    await user.hover(btn.parentElement);
    expect(await screen.findByText(reason)).toBeInTheDocument();
  });

  it("stacks the header and wraps badges/actions cleanly for narrow viewports", () => {
    const longName = "qa-compliance-escalation-workflow-environment";
    const { container } = render(
      withRouter(
        <WorkspaceHeader
          {...baseProps}
          env={{ ...ENV, name: longName, buildStatus: "building" }}
          canRun={false}
          backed
          allowBuildRename
        />,
      ),
    );

    const headerRoot = container.firstElementChild;
    const titleEl = screen.getByText(longName);
    const titleContainer = titleEl.parentElement.parentElement;
    const actionsEl = screen.getByTestId("workspace-header-actions");

    expect(headerRoot).toHaveStyle({ flexDirection: "column" });
    expect(getComputedStyle(titleContainer).minWidth).toBe("0");
    expect(titleEl).toHaveStyle({
      whiteSpace: "nowrap",
      overflow: "hidden",
      textOverflow: "ellipsis",
      maxWidth: "100%",
    });
    expect(titleEl.parentElement).toHaveStyle({ flexWrap: "wrap" });
    expect(actionsEl).toHaveStyle({ flexWrap: "wrap" });
    expect(
      within(actionsEl).getByRole("button", { name: "Run simulation" }),
    ).toBeInTheDocument();
    expect(
      within(actionsEl).getByRole("button", { name: /Cancel build/ }),
    ).toBeInTheDocument();
  });
});

describe("the versions' names", () => {
  it("follow their numbers in the top bar and on the pin", () => {
    versionsResponse.current = {
      agent: [item({ id: "a1", label: "v4", is_default: true })],
      environment: [
        item({ id: "e2", label: "v2", name: "Refunds", is_default: true }),
      ],
      suite: [
        item({
          id: "s3",
          label: "v3",
          name: "More refusals",
          is_default: true,
        }),
      ],
    };
    render(<VersionBar env={VERSIONED_ENV} />);
    expect(screen.getByText("v2 · Refunds")).toBeInTheDocument();
    expect(screen.getByText("v3 · More refusals")).toBeInTheDocument();
    expect(screen.getByText("v4")).toBeInTheDocument();
    render(<EnvVersionPin env={VERSIONED_ENV} />);
    expect(
      screen.getByRole("button", { name: "env v2 · Refunds" }),
    ).toBeInTheDocument();
  });
});

describe("VersionBar", () => {
  afterEach(() => {
    versionsResponse.current = undefined;
  });

  it("states only the scenario count while versioning is off", () => {
    render(<VersionBar env={ENV} envState={{ scenarios: [1, 2, 3, 4] }} />);
    expect(screen.getByText("4 scenarios")).toBeInTheDocument();
    expect(screen.queryByText("×")).toBeNull();
  });

  it("says a design has no agent yet instead of its scenario count", () => {
    render(
      <VersionBar
        env={{ ...ENV, versioning: { enabled: false, untilAgent: true } }}
        envState={{ scenarios: [1, 2] }}
      />,
    );
    expect(screen.getByText("None yet")).toBeInTheDocument();
    expect(
      screen.getByText("Versions start once you connect an agent."),
    ).toBeInTheDocument();
    expect(screen.queryByText("2 scenarios")).not.toBeInTheDocument();
  });

  it("follows agent checks while mounted, the drawer open or not", () => {
    versionsResponse.current = VERSIONS;
    refreshCalls.length = 0;
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1, 2] }} />);
    expect(refreshCalls.at(-1).envId).toBe(VERSIONED_ENV.id);
    expect(refreshCalls.at(-1).versions).toHaveLength(1);
  });

  it("states the default agent, environment and scenario versions", () => {
    versionsResponse.current = VERSIONS;
    const { container } = render(
      <VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1, 2] }} />,
    );
    // Agent first, then the environment it runs against, as one line.
    expect(container).toHaveTextContent(
      "Agent v4×environment v2·scenarios v3·12 scenarios",
    );
    expect(screen.getByText("v2")).toBeInTheDocument();
    expect(screen.getByText("v4")).toBeInTheDocument();
    expect(screen.getByText("v3")).toBeInTheDocument();
    // The count is the default suite's, not the client store's.
    expect(screen.getByText("12 scenarios")).toBeInTheDocument();
  });

  it("says how many scenarios wait unsaved next to the saved count", () => {
    versionsResponse.current = VERSIONS;
    draftsResponse.current = { suite: { scenarioCount: 17 } };
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1] }} />);
    expect(screen.getByText("12 scenarios · 5 unsaved")).toBeInTheDocument();
    draftsResponse.current = undefined;
  });

  it("opens the history of each version it names", async () => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    const onHistory = vi.fn();
    render(
      <VersionBar
        env={VERSIONED_ENV}
        envState={{ scenarios: [1] }}
        onHistory={onHistory}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Agent v4" }));
    await user.click(screen.getByRole("button", { name: "environment v2" }));
    await user.click(screen.getByRole("button", { name: "scenarios v3" }));
    expect(onHistory.mock.calls).toEqual([
      ["agent"],
      ["environment"],
      ["suite"],
    ]);
  });

  it("says before versioning when the environment has no versions yet", () => {
    versionsResponse.current = { agent: [], environment: [], suite: [] };
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1] }} />);
    expect(screen.getAllByText("before versioning")).toHaveLength(1);
    expect(screen.getByText("1 scenario")).toBeInTheDocument();
  });

  it("says being built, not before versioning, while the build runs", () => {
    versionsResponse.current = { agent: [], environment: [], suite: [] };
    render(
      <VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1] }} building />,
    );
    expect(screen.getByText("being built")).toBeInTheDocument();
    expect(screen.queryByText("before versioning")).toBeNull();
  });

  it("shows the target building scenario count from env.counts while building", () => {
    versionsResponse.current = { agent: [], environment: [], suite: [] };
    render(
      <VersionBar
        env={{ ...VERSIONED_ENV, counts: { scenarios: 30 } }}
        envState={{ scenarios: [] }}
        building
      />,
    );
    expect(screen.getByText("Building 30 scenarios")).toBeInTheDocument();
  });

  it("says none, not before versioning, when there is no default agent", () => {
    versionsResponse.current = { ...VERSIONS, agent: [] };
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1] }} />);
    expect(screen.getByText("none")).toBeInTheDocument();
    expect(screen.queryByText("before versioning")).toBeNull();
    expect(screen.getByText("×")).toBeInTheDocument();
  });

  it("names an unnumbered default instead of printing null", () => {
    versionsResponse.current = {
      ...VERSIONS,
      environment: [item({ id: "e9", label: null, is_default: true })],
    };
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1] }} />);
    expect(screen.getByText("Unnumbered version")).toBeInTheDocument();
    expect(screen.queryByText(/null/)).toBeNull();
  });

  it("drops the pairing when the server has switched versioning off", () => {
    versionsResponse.current = "disabled";
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1, 2] }} />);
    expect(screen.queryByText("×")).toBeNull();
    expect(screen.getByText("2 scenarios")).toBeInTheDocument();
  });

  it("calls the agent the environment's default, not the one runs test", async () => {
    const user = userEvent.setup();
    versionsResponse.current = VERSIONS;
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1, 2] }} />);
    await user.hover(screen.getByText("v2"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("default agent version is v4");
    expect(tip).not.toHaveTextContent(/Runs test agent/);
  });

  it("says plainly when there is no default agent version", async () => {
    const user = userEvent.setup();
    versionsResponse.current = { ...VERSIONS, agent: [] };
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1] }} />);
    await user.hover(screen.getByText("v2"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "No default agent version is set for this environment.",
    );
    expect(tip).not.toHaveTextContent(/is none/);
  });

  it("says plainly when there is no environment version yet", async () => {
    const user = userEvent.setup();
    versionsResponse.current = { ...VERSIONS, environment: [] };
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1] }} />);
    await user.hover(screen.getByText("v4"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "This environment has no environment version yet.",
    );
    expect(tip).not.toHaveTextContent(/replay environment before versioning/);
  });

  it("keeps the pairing when a refresh fails after an answer", () => {
    versionsResponse.current = { refreshFailed: VERSIONS };
    render(<VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1, 2] }} />);
    expect(screen.getByText("×")).toBeInTheDocument();
    expect(screen.getByText("v4")).toBeInTheDocument();
  });

  it.each(["loading", "error"])(
    "states no pairing while the versions are %s",
    (answer) => {
      versionsResponse.current = answer;
      render(
        <VersionBar env={VERSIONED_ENV} envState={{ scenarios: [1, 2] }} />,
      );
      expect(screen.queryByText("before versioning")).toBeNull();
      expect(screen.queryByText("×")).toBeNull();
      expect(screen.getByText("2 scenarios")).toBeInTheDocument();
    },
  );

  const SUBJECT = {
    id: "agent-1",
    name: "Single Prompt Agent",
    provider: "retell",
    versions_count: 1,
    active_version: "v1",
  };

  it("names the agent under test and its active version from the API", () => {
    render(
      <VersionBar
        env={{ ...ENV, testSubject: SUBJECT, counts: { scenarios: 3 } }}
        envState={{ scenarios: [1] }}
      />,
    );
    expect(screen.getByText("Single Prompt Agent")).toBeInTheDocument();
    expect(screen.getByText("v1")).toBeInTheDocument();
    expect(screen.queryByText(/^env$/)).toBeNull();
  });

  it('calls an agent with no name on record "Agent", as the Overview card does', () => {
    render(
      <VersionBar
        env={{
          ...ENV,
          testSubject: { ...SUBJECT, name: null },
          counts: { scenarios: 3 },
        }}
        envState={{ scenarios: [1] }}
      />,
    );
    expect(screen.getByText("Agent")).toBeInTheDocument();
    expect(screen.getByText("v1")).toBeInTheDocument();
  });

  it("counts every scenario the environment has, not just the loaded page", () => {
    render(
      <VersionBar
        env={{ ...ENV, testSubject: SUBJECT, counts: { scenarios: 42 } }}
        envState={{ scenarios: [1, 2, 3, 4] }}
      />,
    );
    expect(screen.getByText("42 scenarios")).toBeInTheDocument();
  });

  it("ends a long agent name in an ellipsis, whole in the tooltip", async () => {
    const long =
      "Northwind refunds and rebooking voice assistant for weekend callers";
    render(
      <VersionBar
        env={{ ...ENV, testSubject: { name: long }, counts: { scenarios: 2 } }}
        envState={{}}
      />,
    );
    const name = screen.getByText(long);
    expect(name).toHaveStyle({
      whiteSpace: "nowrap",
      textOverflow: "ellipsis",
      maxWidth: "240px",
    });
    await userEvent.hover(name);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(long);
  });

  it("leaves the agent out when no agent is connected yet", () => {
    render(
      <VersionBar
        env={{ ...ENV, testSubject: null, counts: { scenarios: 0 } }}
        envState={{}}
      />,
    );
    expect(screen.queryByText("Test subject")).toBeNull();
    expect(screen.getByText("0 scenarios")).toBeInTheDocument();
  });
});

describe("WorkspaceHeader locked delete gating", () => {
  afterEach(() => {
    versionsResponse.current = undefined;
  });

  it("disables Delete in the overflow menu with the unlock prerequisite when a version is locked", async () => {
    versionsResponse.current = {
      ...VERSIONS,
      locked_versions: [
        {
          id: "lock-1",
          label: "2026.11.1",
          environment_version_id: "e2",
          environment_label: "v2",
          suite_version_id: "s3",
          suite_label: "v3",
          locked_at: "2026-11-25T08:00:00Z",
          unlocked_at: null,
          train: 10,
          test: 4,
        },
      ],
    };

    const user = userEvent.setup();
    render(
      withRouter(
        <WorkspaceHeader
          env={VERSIONED_ENV}
          envState={{ scenarios: [] }}
          backed
          canRun
        />,
      ),
    );

    await user.click(
      screen.getByRole("button", { name: WORKSPACE_COPY.moreActions }),
    );
    const deleteItem = screen.getByRole("menuitem", {
      name: /delete environment/i,
    });
    expect(deleteItem).toHaveAttribute("aria-disabled", "true");
    expect(deleteItem).toHaveTextContent(
      "Unlock all locked versions before deleting this environment.",
    );
  });
});
