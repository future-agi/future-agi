import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { enqueueSnackbar } from "notistack";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import { updateHarnessEnvironmentSurfaceSites } from "src/api/simulate-environments/harnessEnvironments";
import { harnessDetailToEnvironment } from "src/api/simulate-environments/harnessDetail";
import { overlayDefined } from "src/api/simulate-environments/environment";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import WorldPanel from "../WorldPanel";
import { WORLD_STRIP_COPY } from "../world.constants";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/api/simulate-environments/harnessEnvironments", async (importOriginal) => ({
  ...(await importOriginal()),
  updateHarnessEnvironmentSurfaceSites: vi.fn(),
}));

const NOT_RECORDED =
  "Which tables it reads and changes is not recorded for this environment version";

const status = (tool, value, extra = {}) => ({
  tool,
  status: value,
  reset_between_trials: null,
  runs_at: null,
  writes: false,
  description: "",
  arguments: [],
  returns: [],
  requires: [],
  refuses: "",
  effect: "unknown",
  effects: "",
  tables: { recorded: false, read: [], changed: [], label: NOT_RECORDED },
  ...extra,
});

const builtEnv = {
  detailReady: true,
  tools: [{ name: "lookup_order" }, { name: "issue_refund" }],
  source: { kind: "github", repository: "acme/refund-agent", ref: "main" },
  worldTables: [
    {
      name: "orders",
      rows: 3,
      note: "world_db · postgres",
      fields: [
        { name: "order_id", type: "str" },
        { name: "amount", type: "float" },
      ],
    },
    { name: "refunds", rows: 1, note: null, fields: [] },
  ],
  worldTotalRows: 4,
  stores: [{ capability: "world_db", engine: "postgres", tables: [] }],
  toolStatus: [
    status("lookup_order", "simulated", {
      description: "Finds an order.",
      tables: {
        recorded: true,
        read: ["orders"],
        changed: [],
        label: "Reads orders; changes no table",
      },
    }),
    status("issue_refund", "simulated", {
      description: "Refunds a charge.",
      effect: "write",
      tables: {
        recorded: true,
        read: ["orders"],
        changed: ["refunds"],
        label: "Reads orders; changes refunds",
      },
    }),
    status("summarise", "in_process", { description: "Summarises the call." }),
  ],
};

const renderPanel = (
  env = builtEnv,
  envState = { agent: { typeId: "vapi" } },
  chat = null,
) => render(<WorldPanel env={env} envState={envState} chat={chat} />);

const tableRow = (name) => screen.getByText(name).closest('[role="button"]');

const DRAFTS = { environment: null, suite: null };
const HAND_EDITS_URL =
  "/simulate/api/harness-environments/env-1/drafts/hand-edits/";
const liveChat = () => ({ send: vi.fn(), live: true, busy: false });
// Backed, with versioning on: hand edits show once the drafts are read.
const editableEnv = (extra = {}) => ({
  ...builtEnv,
  id: "env-1",
  versioning: { enabled: true },
  ...extra,
});
const renderEditable = async (env = editableEnv(), chat = liveChat()) => {
  renderPanel(env, undefined, chat);
  await waitFor(() => expect(axios.get).toHaveBeenCalled());
  return chat;
};

const LOOKUP_CHIP = "Finds an order. · reads this table";
const REFUND_CHIP = "Refunds a charge. · changes this table";

beforeEach(() => {
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.get).mockImplementation(async () => ({ data: DRAFTS }));
  vi.mocked(axios.post).mockReset();
  vi.mocked(axios.post).mockImplementation(async () => ({ data: DRAFTS }));
});

afterEach(() => {
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: true,
    canRun: true,
  });
  vi.mocked(enqueueSnackbar).mockClear();
  vi.mocked(updateHarnessEnvironmentSurfaceSites).mockReset();
});

describe("WorldPanel", () => {
  it("says how many tools the agent calls and how many the world answers", () => {
    renderPanel();
    expect(
      screen.getByText(
        "Your agent calls 3 tools; the world answers 2 of them.",
      ),
    ).toBeInTheDocument();
  });

  it("says the world answers every tool when all are simulated", () => {
    renderPanel({
      ...builtEnv,
      toolStatus: builtEnv.toolStatus.slice(0, 2),
    });
    expect(
      screen.getByText(
        "Your agent calls 2 tools; the world answers every one.",
      ),
    ).toBeInTheDocument();
  });

  it("names the agent and its version in the summary", () => {
    renderPanel({
      ...builtEnv,
      testSubject: { name: "Refund bot", active_version: "v3" },
    });
    expect(
      screen.getByText(
        "Agent Refund bot v3 calls 3 tools; the world answers 2 of them.",
      ),
    ).toBeInTheDocument();
  });

  it("names the repository and ref the world was read from", () => {
    renderPanel();
    expect(screen.getByText("refund-agent @ main")).toBeInTheDocument();
  });

  it("shows no origin when the environment was not read from a repository", () => {
    renderPanel({ ...builtEnv, source: { kind: "vapi" } });
    expect(screen.queryByText(/ @ /)).toBeNull();
  });

  it("marks a seeded world as simulated, and a connect-only one not", () => {
    const { unmount } = renderPanel();
    expect(screen.getByText("Simulated")).toBeInTheDocument();
    unmount();
    renderPanel({
      detailReady: true,
      agentMode: "connect_only",
      tools: [{ name: "book_ride" }],
      worldTables: [],
      stores: [],
      toolStatus: [status("book_ride", "in_process")],
    });
    expect(screen.queryByText("Simulated")).toBeNull();
  });

  it("renders seeded tables for provider_import, environment_backed, and repo-backed connect_only worlds", () => {
    for (const agentMode of ["provider_import", "environment_backed", "connect_only"]) {
      const { unmount } = renderPanel({ ...builtEnv, agentMode });
      expect(screen.getByText("World · 2 tables · 3 tools")).toBeInTheDocument();
      unmount();
    }
  });

  it("maps each table with its rows, columns and the tools that use it", () => {
    renderPanel();
    expect(screen.getByText("World · 2 tables · 3 tools")).toBeInTheDocument();
    expect(
      screen.getByText(
        "4 rows. Each table with the tools that use it; a tool opens its details.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Tools that use it")).toBeInTheDocument();
    expect(screen.getByText("world_db · postgres")).toBeInTheDocument();
    expect(screen.queryByText("No tool uses it")).toBeNull();

    const orders = within(tableRow("orders"));
    expect(orders.getByText("3")).toBeInTheDocument();
    expect(orders.getByText("2")).toBeInTheDocument();
    expect(orders.getByText("lookup_order")).toBeInTheDocument();
    expect(orders.queryByText("issue_refund")).toBeNull();

    const refunds = within(tableRow("refunds"));
    expect(refunds.getByText("issue_refund")).toBeInTheDocument();
    expect(refunds.getByText("0")).toBeInTheDocument();

    expect(screen.getByRole("button", { name: LOOKUP_CHIP })).toBeVisible();
    expect(screen.getByRole("button", { name: REFUND_CHIP })).toBeVisible();

    const none = screen.getByText("No table").parentElement;
    expect(within(none).getByText("summarise")).toBeInTheDocument();
  });

  it("adds the row counts when the build reported no total", () => {
    renderPanel({ ...builtEnv, worldTotalRows: undefined });
    expect(
      screen.getByText(
        "4 rows. Each table with the tools that use it; a tool opens its details.",
      ),
    ).toBeInTheDocument();
  });

  it("opens and folds a table's columns", async () => {
    const user = userEvent.setup();
    renderPanel();
    const orders = tableRow("orders");
    expect(orders).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("order_id")).toBeNull();

    await user.click(orders);
    expect(orders).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("order_id")).toBeInTheDocument();
    expect(screen.getByText("float")).toBeInTheDocument();

    await user.click(orders);
    expect(screen.queryByText("order_id")).toBeNull();

    orders.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByText("order_id")).toBeInTheDocument();
  });

  it("does not fold a table open when one of its tools is clicked", async () => {
    const user = userEvent.setup();
    renderPanel();
    const orders = tableRow("orders");
    await user.click(screen.getByRole("button", { name: LOOKUP_CHIP }));
    expect(screen.getByText("Finds an order.")).toBeInTheDocument();
    expect(orders).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("order_id")).toBeNull();
  });

  it("puts the tools that use no table in a row of their own", () => {
    renderPanel({
      ...builtEnv,
      toolStatus: builtEnv.toolStatus.map((t) => ({
        ...t,
        tables: { recorded: true, read: [], changed: [], label: "" },
      })),
    });
    expect(screen.getAllByText("No tool uses it")).toHaveLength(2);
    const none = within(screen.getByText("No table").parentElement);
    expect(none.getByText("lookup_order")).toBeInTheDocument();
    expect(none.getByText("issue_refund")).toBeInTheDocument();
    expect(none.getByText("summarise")).toBeInTheDocument();
  });

  // The rows a ready release answers with (test_harness_environment_evidence.py):
  // its world answers every tool, and which tables they use is not recorded.
  it("says a ready release answers its tools, and not that nothing uses its tables", () => {
    renderPanel({
      ...builtEnv,
      toolStatus: ["verify_identity", "get_balance"].map((tool) =>
        status(tool, "simulated", {
          status_label: "Simulated",
          status_reason: null,
          description: "Verify.",
        }),
      ),
    });
    expect(
      screen.getByText(
        "Your agent calls 2 tools; the world answers every one.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("All tools: Simulated")).toBeInTheDocument();
    expect(screen.queryByText("No tool uses it")).toBeNull();
    expect(screen.queryByText("No table")).toBeNull();
    // Once per table, once beside the tools.
    const notes = screen.getAllByText("Not recorded");
    expect(notes).toHaveLength(3);
    const tools = within(notes[2].parentElement);
    expect(tools.getByText("verify_identity")).toBeInTheDocument();
    expect(tools.getByText("get_balance")).toBeInTheDocument();
  });

  it("counts the tools in each tier above the tables", () => {
    renderPanel();
    expect(screen.getByText("2 tools: Simulated")).toBeInTheDocument();
    expect(
      screen.getByText("1 tool: Runs inside the agent"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Unsupported/)).toBeNull();
  });

  it("says all tools share a tier when they do", () => {
    renderPanel({ ...builtEnv, toolStatus: builtEnv.toolStatus.slice(0, 2) });
    expect(screen.getByText("All tools: Simulated")).toBeInTheDocument();
  });

  it("lists the tools by where they run when the world has no tables", () => {
    renderPanel({ ...builtEnv, worldTables: [] });
    expect(screen.getByText("Tools · 3")).toBeInTheDocument();
    expect(
      screen.getByRole("group", { name: "Simulated" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("group", { name: "Runs inside the agent" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Unsupported" })).toBeNull();
    expect(screen.queryByText(/^World · /)).toBeNull();
  });

  it("opens a tool's details from the World card and closes them", async () => {
    const user = userEvent.setup();
    renderPanel();
    expect(screen.queryByText("Finds an order.")).toBeNull();

    await user.click(screen.getByRole("button", { name: LOOKUP_CHIP }));
    expect(screen.getByText("Finds an order.")).toBeInTheDocument();
    expect(screen.getByText("Reads")).toBeInTheDocument();

    await user.keyboard("{Escape}");
    expect(screen.queryByText("Finds an order.")).toBeNull();
  });

  it("opens a tool's details from the tools list", async () => {
    const user = userEvent.setup();
    renderPanel({ ...builtEnv, worldTables: [] });
    await user.click(
      screen.getByRole("button", { name: "Show the contract of issue_refund" }),
    );
    expect(screen.getByText("Changes")).toBeInTheDocument();
    expect(screen.getByText("refunds")).toBeInTheDocument();
  });

  it("offers no Remove without a builder chat", async () => {
    const user = userEvent.setup();
    renderPanel(editableEnv());
    await user.click(screen.getByRole("button", { name: REFUND_CHIP }));
    expect(
      screen.queryByRole("button", { name: "Remove from the world" }),
    ).toBeNull();
  });

  it("offers no Remove or Edit with versioning off", async () => {
    const user = userEvent.setup();
    renderPanel(builtEnv, undefined, liveChat());
    await user.click(screen.getByRole("button", { name: REFUND_CHIP }));
    expect(
      screen.queryByRole("button", { name: "Remove from the world" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Edit issue_refund" }),
    ).toBeNull();
  });

  it("removes a tool by hand from its drawer once confirmed", async () => {
    const user = userEvent.setup();
    const chat = await renderEditable();
    await user.click(screen.getByRole("button", { name: REFUND_CHIP }));
    await user.click(
      await screen.findByRole("button", { name: "Remove from the world" }),
    );
    expect(screen.getByText("Remove issue_refund?")).toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Remove tool" }));
    expect(axios.post).toHaveBeenCalledWith(HAND_EDITS_URL, {
      expected_revision: 0,
      kind: "tool",
      op: "remove",
      key: "issue_refund",
    });
    await waitFor(() =>
      expect(screen.queryByText("Remove issue_refund?")).toBeNull(),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith("Added to unsaved changes", {
      variant: "success",
    });
    expect(screen.queryByText("Refunds a charge.")).toBeNull();
    expect(chat.send).not.toHaveBeenCalled();
  });

  it("removes a hosted agent's tool from its row, with no drawer", async () => {
    const user = userEvent.setup();
    await renderEditable(
      editableEnv({ source: { kind: "provider" }, worldTables: [] }),
    );
    expect(screen.queryByRole("button", { name: REFUND_CHIP })).toBeNull();

    await user.click(
      await screen.findByRole("button", {
        name: "Remove issue_refund from the world",
      }),
    );
    await user.click(screen.getByRole("button", { name: "Remove tool" }));
    expect(axios.post).toHaveBeenCalledWith(HAND_EDITS_URL, {
      expected_revision: 0,
      kind: "tool",
      op: "remove",
      key: "issue_refund",
    });
  });

  it("keeps the confirm open with the server's words when the tool is in use", async () => {
    vi.mocked(axios.post).mockRejectedValueOnce({
      error: "tool_in_use",
      statusCode: 422,
      message: "issue_refund is called by the scenario Late refund.",
      scenario_names: ["Late refund"],
    });
    const user = userEvent.setup();
    await renderEditable(editableEnv({ source: { kind: "provider" } }));
    await user.click(
      await screen.findByRole("button", {
        name: "Remove issue_refund from the world",
      }),
    );
    await user.click(screen.getByRole("button", { name: "Remove tool" }));
    expect(
      await screen.findByText(
        "issue_refund is called by the scenario Late refund.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Remove issue_refund?")).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("edits a tool's text, prefilled from its status row, sending only what changed", async () => {
    const env = editableEnv({
      source: { kind: "provider" },
      toolStatus: builtEnv.toolStatus.map((row) =>
        row.tool === "issue_refund"
          ? {
              ...row,
              effects: "adds a refund row",
              refuses: "orders older than 30 days",
            }
          : row,
      ),
    });
    const user = userEvent.setup();
    await renderEditable(env);
    await user.click(
      await screen.findByRole("button", { name: "Edit issue_refund" }),
    );
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByRole("textbox", { name: "Description" }),
    ).toHaveValue("Refunds a charge.");
    expect(
      within(dialog).getByRole("textbox", { name: "Refuses" }),
    ).toHaveValue("orders older than 30 days");
    const effects = within(dialog).getByRole("textbox", { name: "Effects" });
    expect(effects).toHaveValue("adds a refund row");
    const save = within(dialog).getByRole("button", { name: "Save change" });
    expect(save).toBeDisabled();

    await user.type(effects, " and marks the order refunded");
    expect(save).toBeEnabled();
    await user.click(save);
    expect(axios.post).toHaveBeenCalledWith(HAND_EDITS_URL, {
      expected_revision: 0,
      kind: "tool",
      op: "edit",
      key: "issue_refund",
      tool_fields: {
        effects: "adds a refund row and marks the order refunded",
      },
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("shows no build-time tool once the read contract has none left", () => {
    const { env: detail } = harnessDetailToEnvironment({
      id: "env-1",
      overview: { id: "env-1", name: "Refunds" },
      contract: { tools: [], tool_status: [] },
    });
    renderPanel(overlayDefined({ ...builtEnv, worldTables: [] }, detail), {});
    // The build-time tools would still count, and show the capability graph.
    expect(
      screen.queryByRole("button", { name: /Capability graph/ }),
    ).toBeNull();
    expect(screen.queryByText("lookup_order")).toBeNull();
    expect(screen.queryByText("issue_refund")).toBeNull();
  });

  it("sends nothing when the removal is cancelled", async () => {
    const user = userEvent.setup();
    const chat = await renderEditable();
    await user.click(screen.getByRole("button", { name: REFUND_CHIP }));
    await user.click(
      await screen.findByRole("button", { name: "Remove from the world" }),
    );
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(axios.post).not.toHaveBeenCalled();
    expect(chat.send).not.toHaveBeenCalled();
    expect(screen.getByText("Refunds a charge.")).toBeInTheDocument();
  });

  it.each([
    ["the builder is not live", { live: false, busy: false }, true],
    ["the builder is busy", { live: true, busy: true }, true],
    ["the viewer cannot edit", { live: true, busy: false }, false],
  ])("blocks Remove and Edit when %s", async (_, state, canEdit) => {
    vi.mocked(useSimulationAccess).mockReturnValue({ canEdit, canRun: true });
    const user = userEvent.setup();
    await renderEditable(editableEnv(), { send: vi.fn(), ...state });
    await user.click(screen.getByRole("button", { name: REFUND_CHIP }));
    expect(
      await screen.findByRole("button", { name: "Remove from the world" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Edit issue_refund" }),
    ).toBeDisabled();
  });

  it("keeps the capability graph folded until asked for", () => {
    renderPanel();
    expect(
      screen.getByRole("button", { name: /Capability graph/ }),
    ).toHaveAttribute("aria-expanded", "false");
  });

  it("shows the no-world card for a ready environment with no tables and no stores", () => {
    renderPanel({
      detailReady: true,
      buildStatus: "ready",
      tools: [{ name: "book_ride" }],
      worldTables: [],
      stores: [],
      toolStatus: [status("book_ride", "in_process")],
    });
    expect(screen.getByText("No world to reset")).toBeInTheDocument();
    expect(
      screen.getByText("book_ride", { selector: "span" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^World · /)).toBeNull();
  });

  it("shows a connect-only agent no world while it builds, whatever its harness tables", () => {
    renderPanel({
      detailReady: true,
      buildStatus: "building",
      agentMode: "connect_only",
      tools: [{ name: "book_ride" }],
      stores: [
        { tables: [{ name: "harness_calls", rows: 3, internal: true }] },
      ],
      toolStatus: [status("book_ride", "in_process")],
    });
    expect(screen.getByText("No world to reset")).toBeInTheDocument();
    expect(screen.queryByText("Simulated")).toBeNull();
    expect(screen.queryByText("Writing the world")).toBeNull();
  });

  it("does not call a stopped build's unsealed world a no-world one", () => {
    renderPanel({
      detailReady: true,
      buildStatus: "failed",
      agentMode: "environment_backed",
      tools: [{ name: "book_ride" }],
      worldTables: [],
      stores: [],
      toolStatus: [status("book_ride", "simulated")],
    });
    expect(screen.queryByText("No world to reset")).toBeNull();
  });

  it("leaves the row count out of the world card when no rows are seeded", () => {
    renderPanel({
      ...builtEnv,
      worldTables: builtEnv.worldTables.map((table) => ({ ...table, rows: 0 })),
      worldTotalRows: 0,
    });
    expect(
      screen.getByText(
        "Each table with the tools that use it; a tool opens its details.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^0 rows/)).toBeNull();
  });

  it("leaves the tools row out of the no-world card when there are none", () => {
    renderPanel({
      detailReady: true,
      agentMode: "connect_only",
      tools: [],
      worldTables: [],
      stores: [],
      toolStatus: [],
    });
    expect(screen.queryByText(/^Tools · /)).toBeNull();
  });

  it("does not call an environment without detail yet a no-world one", () => {
    renderPanel({ tools: [{ name: "book_ride" }] });
    expect(screen.queryByText("No world to reset")).toBeNull();
  });

  it("shows none of the sample-only parts", () => {
    renderPanel();
    expect(screen.queryByText("Try the tools yourself")).toBeNull();
    expect(screen.queryByText("Add tools")).toBeNull();
    expect(screen.queryByText(/Fixed|Recorded|Live/)).toBeNull();
    expect(screen.queryByText(/Scenario checks/)).toBeNull();
  });

  describe("browser & computer-use surface (BrowserSitesCard)", () => {
    const surfaceEnv = {
      id: "env-cua-1",
      detailReady: true,
      worldTables: [],
      toolStatus: [],
      worldSurface: {
        kind: "desktop",
        works_by: "screen",
        viewport: { width: 1280, height: 800 },
        allowed_sites: ["docs.acme.com"],
        simulated_sites: [
          {
            name: "Acme Admin",
            host: "acme-admin.world",
            seed: "Seed A",
            pages: 4,
            reset_seconds: 1.8,
          },
        ],
        read_only_writes: true,
        max_parallel_browsers: 2,
      },
    };

    it("renders BrowserSitesCard even when worldTables and toolStatus are empty", () => {
      render(<WorldPanel env={surfaceEnv} backed />);
      expect(screen.getByTestId("browser-sites-card")).toBeInTheDocument();
      expect(screen.getByText("Acme Admin")).toBeInTheDocument();
      expect(screen.getByText("docs.acme.com")).toBeInTheDocument();
      expect(screen.getByText("Works by: Screen")).toBeInTheDocument();
      expect(screen.getByText("1280 × 800")).toBeInTheDocument();
    });

    it("persists added allowed site via updateHarnessEnvironmentSurfaceSites and invalidates query cache", async () => {
      vi.mocked(updateHarnessEnvironmentSurfaceSites).mockResolvedValueOnce({
        surface: { allowed_sites: ["docs.acme.com", "checkout.stripe.com"] },
      });
      const queryClient = new QueryClient();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
      const user = userEvent.setup();

      render(
        <QueryClientProvider client={queryClient}>
          <WorldPanel env={surfaceEnv} backed />
        </QueryClientProvider>,
      );

      await user.type(
        screen.getByTestId("allow-site-input"),
        "checkout.stripe.com",
      );
      await user.click(screen.getByTestId("allow-site-button"));

      expect(updateHarnessEnvironmentSurfaceSites).toHaveBeenCalledTimes(1);
      expect(updateHarnessEnvironmentSurfaceSites).toHaveBeenCalledWith(
        "env-cua-1",
        { browser_allowed_sites: ["docs.acme.com", "checkout.stripe.com"] },
      );
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["harness-environment", "env-cua-1"],
      });
      expect(enqueueSnackbar).toHaveBeenCalledWith("Allowed sites updated", {
        variant: "success",
      });
    });

    it("keeps a saved site on screen when the environment was read again while it saved", async () => {
      let answer;
      vi.mocked(updateHarnessEnvironmentSurfaceSites).mockReturnValueOnce(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      const user = userEvent.setup();
      const { rerender } = render(<WorldPanel env={surfaceEnv} backed />);
      await user.type(
        screen.getByTestId("allow-site-input"),
        "checkout.stripe.com",
      );
      await user.click(screen.getByTestId("allow-site-button"));

      const readBeforeTheSave = {
        ...surfaceEnv,
        worldSurface: {
          ...surfaceEnv.worldSurface,
          allowed_sites: ["docs.acme.com", "status.acme.com"],
        },
      };
      rerender(<WorldPanel env={readBeforeTheSave} backed />);
      expect(screen.getByText("status.acme.com")).toBeInTheDocument();
      answer({
        surface: { allowed_sites: ["docs.acme.com", "checkout.stripe.com"] },
      });

      expect(
        await screen.findByText("checkout.stripe.com"),
      ).toBeInTheDocument();
    });

    it("shows accurate browser/desktop surface action copy instead of 'the world answers none of them'", () => {
      render(
        <WorldPanel
          env={{
            ...surfaceEnv,
            worldSurface: { ...surfaceEnv.worldSurface, kind: "browser", works_by: "page" },
            toolStatus: [
              status("click", "surface"),
              status("type", "surface"),
              status("navigate", "surface"),
            ],
          }}
          backed
        />,
      );
      expect(
        screen.getByText("3 browser actions run against simulated sites."),
      ).toBeInTheDocument();
      expect(screen.queryByText(/answers none of them/i)).toBeNull();
    });

    it("hides allow-site editor when locked or when viewer cannot edit", () => {
      const { rerender } = render(
        <WorldPanel env={surfaceEnv} backed locked />,
      );
      expect(screen.queryByTestId("allow-site-input")).toBeNull();

      vi.mocked(useSimulationAccess).mockReturnValue({
        canEdit: false,
        canRun: true,
      });
      rerender(<WorldPanel env={surfaceEnv} backed locked={false} />);
      expect(screen.queryByTestId("allow-site-input")).toBeNull();
    });

    it("sends a chat instruction when Request a simulated site is clicked", async () => {
      const user = userEvent.setup();
      const chat = { send: vi.fn(), live: true, busy: false };
      render(<WorldPanel env={surfaceEnv} backed chat={chat} />);
      await user.click(
        screen.getByRole("button", { name: /Request a simulated site/i }),
      );
      expect(chat.send).toHaveBeenCalledWith(
        "Add a new simulated website to this environment.",
      );
    });

    it("renders the evals-only RL-blocked banner when certification failed or when live_sites is true", () => {
      const { rerender } = render(
        <WorldPanel
          env={{
            ...surfaceEnv,
            worldSurface: {
              ...surfaceEnv.worldSurface,
              cua_certification: {
                certified: false,
                passed_count: 3,
                total_checks: 4,
                checks: [
                  { name: "reset_idempotency", status: "passed", passed: true },
                  { name: "zero_action_baseline", status: "failed", passed: false },
                ],
              },
              rl_blocked_reason: "cua_certification_failed",
            },
          }}
          backed
        />,
      );
      expect(screen.getByTestId("cua-rl-blocked-banner")).toHaveTextContent(
        "Evals only. RL serving is blocked because certification failed.",
      );

      rerender(
        <WorldPanel
          env={{
            ...surfaceEnv,
            worldSurface: {
              ...surfaceEnv.worldSurface,
              live_sites: true,
              rl_blocked_reason: "live_site",
            },
          }}
          backed
        />,
      );
      expect(screen.getByTestId("cua-rl-blocked-banner")).toHaveTextContent(
        "Evals only. RL serving is blocked because this environment uses a live site. Live site — results are not reproducible.",
      );
    });

    it("formats WORLD_STRIP_COPY.summary accurately for Live Web and URL-to-Gym replay/hybrid/clone surfaces", () => {
      const liveSummary = WORLD_STRIP_COPY.summary("WebBot", 3, 0, {
        surfaceCount: 3,
        worldSurface: { kind: "browser", works_by: "page", live_sites: true },
      });
      expect(liveSummary).toBe(
        "3 browser actions run against live websites (eval-only).",
      );
      expect(liveSummary).not.toMatch(/simulated sites/i);

      const remoteSummary = WORLD_STRIP_COPY.summary(null, 2, 0, {
        surfaceCount: 2,
        worldSurface: {
          kind: "browser",
          works_by: "page",
          remote_browser: { provider: "browserbase" },
        },
      });
      expect(remoteSummary).toBe(
        "2 browser actions run against live websites (eval-only).",
      );
      expect(remoteSummary).not.toMatch(/simulated sites/i);

      expect(
        WORLD_STRIP_COPY.summary(null, 4, 0, {
          surfaceCount: 4,
          worldSurface: {
            kind: "browser",
            works_by: "page",
            url_gym: { track: "replay", target_host: "docs.acme.com" },
          },
        }),
      ).toBe("4 browser actions replay a sealed offline capture of docs.acme.com.");

      expect(
        WORLD_STRIP_COPY.summary(null, 2, 1, {
          surfaceCount: 2,
          worldSurface: {
            kind: "browser",
            works_by: "page",
            url_gym: { track: "hybrid", target_host: "docs.acme.com" },
          },
        }),
      ).toBe(
        "2 browser actions replay a sealed offline capture of docs.acme.com with live write handlers. The world answers 1 additional tool.",
      );

      expect(
        WORLD_STRIP_COPY.summary(null, 5, 0, {
          surfaceCount: 5,
          worldSurface: {
            kind: "desktop",
            works_by: "screen",
            url_gym: { track: "clone", target_host: "docs.acme.com" },
          },
        }),
      ).toBe("5 desktop actions run against a full-stack clone of docs.acme.com.");
    });

    it("renders WorldPanel with a URL-to-Gym replay surface and accurate strip summary", () => {
      render(
        <WorldPanel
          env={{
            ...surfaceEnv,
            worldSurface: {
              ...surfaceEnv.worldSurface,
              kind: "browser",
              works_by: "page",
              url_gym: {
                track: "replay",
                target_host: "docs.acme.com",
                capture_date: "2026-12-09",
                origins: 3,
                miss_rate: 0.02,
                structural_score: 0.98,
              },
              cua_certification: {
                certified: true,
                passed_count: 5,
                total_checks: 5,
                checks: [
                  { name: "reset_idempotency", status: "passed", passed: true },
                  { name: "zero_action_baseline", status: "passed", passed: true },
                  { name: "reference_rollout", status: "passed", passed: true },
                  { name: "cheat_spoof_probe", status: "passed", passed: true },
                  { name: "clone_integrity", status: "passed", passed: true },
                ],
              },
            },
            toolStatus: [
              status("click", "surface"),
              status("type", "surface"),
              status("navigate", "surface"),
            ],
          }}
          backed
        />,
      );

      expect(
        screen.getByText(
          "3 browser actions replay a sealed offline capture of docs.acme.com.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByTestId("url-gym-track-chip")).toHaveTextContent(
        "Replay (pixel-identical)",
      );
      expect(screen.getByTestId("url-gym-captured-chip")).toHaveTextContent(
        "Captured 2026-12-09",
      );
      expect(screen.getByTestId("cua-cert-check-clone_integrity")).toHaveTextContent(
        "Clone integrity · passed",
      );
    });
  });
});
