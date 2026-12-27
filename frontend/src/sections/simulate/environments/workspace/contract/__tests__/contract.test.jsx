import { describe, it, expect, vi, beforeEach } from "vitest";
import userEvent from "@testing-library/user-event";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import { harnessDetailToEnvironment } from "src/api/simulate-environments/harnessDetail";
import { overlayDefined } from "src/api/simulate-environments/environment";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import RlContractPanel from "../RlContractPanel";
import { WORKERS_COPY } from "../workers.constants";

vi.mock("../../../hooks/useSimulationAccess", () => ({ default: vi.fn() }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const env = {
  name: "Refund Copilot",
  rules: [
    "Never disclose another caller's data.",
    "Only refund verified callers.",
  ],
  useCases: ["Refund a late order", "Cancel a booking"],
  endConditions: {
    ended_reasons: ["customer-ended-call", "silence-timed-out"],
    max_turns: 10,
    max_duration_seconds: 3600,
    clock: "real-time",
  },
};

const liveChat = (extra = {}) => ({
  send: vi.fn(),
  busy: false,
  live: true,
  ...extra,
});

const renderPanel = (props = {}) =>
  render(<RlContractPanel env={env} backed {...props} />);

// What GET drafts/ answers; a hand edit answers the same shape.
let draftsBody;

beforeEach(() => {
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: true,
    canRun: true,
  });
  vi.mocked(enqueueSnackbar).mockClear();
  draftsBody = { environment: null, suite: null };
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.get).mockImplementation(async () => ({ data: draftsBody }));
  vi.mocked(axios.post).mockReset();
  vi.mocked(axios.post).mockImplementation(async () => ({ data: draftsBody }));
});

// A backed environment with versioning on and its contract read. R2 ends in a space, as the API may send it.
const editableEnv = {
  ...env,
  id: "env-1",
  versioning: { enabled: true },
  contractReady: true,
  objective: "Refund late orders within policy.",
  rules: [
    "Never disclose another caller's data.",
    "Only refund verified callers. ",
  ],
};

const HAND_EDITS_URL =
  "/simulate/api/harness-environments/env-1/drafts/hand-edits/";

// Renders an editable panel and waits for the drafts, which carry the revision.
const renderEditable = async (props = {}) => {
  const chat = props.chat || liveChat();
  renderPanel({ env: editableEnv, ...props, chat });
  await screen.findByRole("button", { name: /Add rule/ });
  return chat;
};

describe("RlContractPanel", () => {
  it("lists the rules from the agent's prompt, numbered by position", () => {
    renderPanel();
    expect(screen.getByText("Rules (2)")).toBeInTheDocument();
    expect(screen.getByText("From the agent's prompt")).toBeInTheDocument();
    expect(screen.getByText("R1")).toBeInTheDocument();
    expect(screen.getByText("R2")).toBeInTheDocument();
    expect(
      screen.getByText("Only refund verified callers."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/sub-goal/)).toBeNull();
    expect(screen.getAllByText("Not tested")).toHaveLength(2);
  });

  it("shows how many scenarios cover a rule through its sub-goal and links to them", async () => {
    const user = userEvent.setup();
    const onGo = vi.fn();
    renderPanel({
      env: {
        ...env,
        ruleDetails: [
          {
            text: "Only refund verified callers.",
            sub_goal: "identity_checked",
          },
        ],
      },
      scenarios: [
        { subTasks: [{ id: "identity_checked" }] },
        { subTasks: [{ id: "refund_issued" }] },
        { subTasks: [{ id: "refund_issued" }, { id: "identity_checked" }] },
      ],
      onGo,
    });

    expect(screen.getAllByText("Not tested")).toHaveLength(1);
    await user.click(screen.getByText("1 sub-goal · 2 scenarios"));
    expect(onGo).toHaveBeenCalledWith("scenarios");
  });

  it("never counts zero scenarios on a rule's coverage", () => {
    renderPanel({
      env: {
        ...env,
        ruleDetails: [
          {
            text: "Only refund verified callers.",
            sub_goal: "identity_checked",
          },
        ],
      },
      scenarios: [],
    });

    expect(screen.getByText("1 sub-goal")).toBeInTheDocument();
    expect(screen.queryByText(/0 scenarios/)).toBeNull();
  });

  it("leaves the coverage out until the scenarios are written", () => {
    renderPanel({
      env: {
        ...env,
        ruleDetails: [
          {
            text: "Only refund verified callers.",
            sub_goal: "identity_checked",
          },
        ],
      },
      coverageReady: false,
    });

    expect(screen.getByText("Rules (2)")).toBeInTheDocument();
    expect(screen.queryByText("Not tested")).toBeNull();
    expect(screen.queryByText(/sub-goal/)).toBeNull();
  });

  it("leaves the rules card out when there are no rules and nothing to add them with", () => {
    renderPanel({ env: { ...env, rules: [] } });
    expect(screen.queryByText(/^Rules/)).toBeNull();
  });

  it("keeps an empty rules card when a rule can be added, with no zero count", async () => {
    await renderEditable({ env: { ...editableEnv, rules: [] } });
    expect(screen.getByText("Rules")).toBeInTheDocument();
    expect(screen.queryByText("Rules (0)")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Add rule" }),
    ).toBeInTheDocument();
  });

  it("lists the use cases", () => {
    renderPanel();
    expect(screen.getByText("Use cases (2)")).toBeInTheDocument();
    expect(screen.getByText("U1")).toBeInTheDocument();
    expect(screen.getByText("Cancel a booking")).toBeInTheDocument();
  });

  it("no longer shows the world, tools or capability graph", () => {
    renderPanel({
      env: {
        ...env,
        worldTables: [{ name: "orders", rows: 1, fields: [] }],
        toolStatus: [{ tool: "lookup_order", status: "simulated" }],
      },
    });
    expect(screen.queryByText(/^World/)).toBeNull();
    expect(screen.queryByText(/^Tools/)).toBeNull();
    expect(screen.queryByText("Capability graph")).toBeNull();
  });

  it("says when a conversation ends, from the real end conditions", () => {
    renderPanel();
    expect(screen.getByText("When a conversation ends")).toBeInTheDocument();
    expect(screen.getByText("It ends")).toBeInTheDocument();
    expect(screen.getByText("customer-ended-call")).toBeInTheDocument();
    expect(screen.getByText("It's cut off")).toBeInTheDocument();
    expect(screen.getByText("10 agent turns")).toBeInTheDocument();
    expect(screen.getByText("60 minutes")).toBeInTheDocument();
    expect(screen.getByText("Time · Real time")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Pauses and slow replies are part of the test, so time runs as it would on a real call.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Same starting data every time")).toBeNull();
  });

  it("says the end conditions are not authored yet instead of showing sample ones", () => {
    renderPanel({ env: { ...env, endConditions: null } });
    expect(screen.getByText("Not authored yet")).toBeInTheDocument();
    expect(
      screen.getByText(
        /The build writes these once it has read how a run of this agent ends/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("It ends")).toBeNull();
  });

  it("says a template or fork has no end conditions because it was never built", () => {
    renderPanel({ env: { ...env, endConditions: null }, backed: false });
    expect(
      screen.getByText("This environment hasn't been built, so it has none."),
    ).toBeInTheDocument();
  });

  it("offers no actions without a builder chat", () => {
    renderPanel({ env: editableEnv });
    expect(screen.queryByRole("button", { name: /Add rule/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit rule R1" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove rule R1" })).toBeNull();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("offers no actions with versioning off, since edits wait as unsaved changes", () => {
    renderPanel({
      env: { ...editableEnv, versioning: { enabled: false } },
      chat: liveChat(),
    });
    expect(screen.queryByRole("button", { name: /Add rule/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit objective" })).toBeNull();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("offers no actions on a locked template", () => {
    renderPanel({ env: editableEnv, chat: liveChat(), locked: true });
    expect(screen.queryByRole("button", { name: /Add rule/ })).toBeNull();
  });

  it("rewords a rule by hand, naming it by its text as the API sent it", async () => {
    const user = userEvent.setup();
    const chat = await renderEditable();

    await user.click(screen.getByRole("button", { name: "Edit rule R2" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Edit rule R2")).toBeInTheDocument();
    expect(within(dialog).queryByText(/builder/)).toBeNull();

    const field = within(dialog).getByRole("textbox", { name: "Rule" });
    await user.clear(field);
    await user.type(field, "  Only refund callers who passed verification. ");
    await user.click(
      within(dialog).getByRole("button", { name: "Save change" }),
    );

    expect(axios.post).toHaveBeenCalledWith(HAND_EDITS_URL, {
      expected_revision: 0,
      kind: "rule",
      op: "edit",
      key: "Only refund verified callers. ",
      text: "Only refund callers who passed verification.",
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(enqueueSnackbar).toHaveBeenCalledWith("Added to unsaved changes", {
      variant: "success",
    });
    expect(chat.send).not.toHaveBeenCalled();
  });

  it("sends the open draft's revision", async () => {
    draftsBody = {
      environment: { id: "d1", label: "v3", status: "draft", revision: 7 },
      suite: null,
    };
    const user = userEvent.setup();
    await renderEditable();
    await user.click(screen.getByRole("button", { name: /Add rule/ }));
    const dialog = screen.getByRole("dialog");
    await user.type(
      within(dialog).getByRole("textbox", { name: "Rule" }),
      "Confirm the amount before refunding.",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Save change" }),
    );
    expect(axios.post).toHaveBeenCalledWith(HAND_EDITS_URL, {
      expected_revision: 7,
      kind: "rule",
      op: "add",
      text: "Confirm the amount before refunding.",
    });
  });

  it("adds a use case with no key and removes one with no text", async () => {
    const user = userEvent.setup();
    await renderEditable();

    await user.click(screen.getByRole("button", { name: /Add use case/ }));
    let dialog = screen.getByRole("dialog");
    await user.type(
      within(dialog).getByRole("textbox", { name: "Use case" }),
      "Change a delivery address",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Save change" }),
    );
    expect(axios.post).toHaveBeenLastCalledWith(HAND_EDITS_URL, {
      expected_revision: 0,
      kind: "use_case",
      op: "add",
      text: "Change a delivery address",
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await user.click(
      screen.getByRole("button", { name: "Remove use case U1" }),
    );
    dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Remove use case U1")).toBeInTheDocument();
    await user.click(
      within(dialog).getByRole("button", { name: "Remove use case" }),
    );
    expect(axios.post).toHaveBeenLastCalledWith(HAND_EDITS_URL, {
      expected_revision: 0,
      kind: "use_case",
      op: "remove",
      key: "Refund a late order",
    });
  });

  it("shows the objective and rewords it with no key", async () => {
    const user = userEvent.setup();
    await renderEditable();
    expect(screen.getByText("Objective")).toBeInTheDocument();
    expect(
      screen.getByText("Refund late orders within policy."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Add objective/ })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Remove objective" }),
    ).toBeNull();

    await user.click(screen.getByRole("button", { name: "Edit objective" }));
    const dialog = screen.getByRole("dialog");
    const field = within(dialog).getByRole("textbox", { name: "Objective" });
    await user.clear(field);
    await user.type(field, "Refund late orders.");
    await user.click(
      within(dialog).getByRole("button", { name: "Save change" }),
    );
    expect(axios.post).toHaveBeenCalledWith(HAND_EDITS_URL, {
      expected_revision: 0,
      kind: "objective",
      op: "edit",
      text: "Refund late orders.",
    });
  });

  it("offers to set an objective the contract doesn't have", async () => {
    const user = userEvent.setup();
    await renderEditable({ env: { ...editableEnv, objective: null } });
    expect(screen.getByText("No objective yet.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Set objective" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Set objective")).toBeInTheDocument();
    await user.type(
      within(dialog).getByRole("textbox", { name: "Objective" }),
      "Refund late orders.",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Save change" }),
    );
    expect(axios.post).toHaveBeenCalledWith(HAND_EDITS_URL, {
      expected_revision: 0,
      kind: "objective",
      op: "edit",
      text: "Refund late orders.",
    });
  });

  it("shows the objective the Overview describes, from one mapped detail", () => {
    const { env: mapped } = harnessDetailToEnvironment({
      id: "env-1",
      overview: { id: "env-1", name: "Refunds", description: "Old words" },
      contract: { one_liner: "Refund late orders.", hard_constraints: [] },
    });
    renderPanel({ env: mapped });
    expect(mapped.description).toBe("Refund late orders.");
    expect(screen.getByText(mapped.description)).toBeInTheDocument();
  });

  it("shows the empty rules card, with no build-time rule, once the read contract has none left", async () => {
    const jobPoll = {
      ...editableEnv,
      rules: ["Only refund verified callers."],
    };
    const { env: detail } = harnessDetailToEnvironment({
      id: "env-1",
      overview: { id: "env-1", name: "Refunds" },
      contract: { one_liner: "Refund late orders.", hard_constraints: [] },
    });
    await renderEditable({ env: overlayDefined(jobPoll, detail) });
    expect(screen.getByText("Rules")).toBeInTheDocument();
    expect(screen.queryByText("Rules (1)")).toBeNull();
    expect(screen.queryByText("Only refund verified callers.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit rule R1" })).toBeNull();
  });

  it("keeps the dialog open with the server's words when the edit is refused", async () => {
    vi.mocked(axios.post).mockRejectedValueOnce({
      error: "design_keep_one_use_case",
      statusCode: 422,
      message: "Keep at least one use case: the design needs one to test.",
    });
    const user = userEvent.setup();
    await renderEditable();
    await user.click(
      screen.getByRole("button", { name: "Remove use case U1" }),
    );
    await user.click(screen.getByRole("button", { name: "Remove use case" }));
    const dialog = screen.getByRole("dialog");
    expect(
      await within(dialog).findByText(
        "Keep at least one use case: the design needs one to test.",
      ),
    ).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("shows the server's words when the edited rule is gone", async () => {
    vi.mocked(axios.post).mockRejectedValueOnce({
      error: "hand_edit_target_not_found",
      statusCode: 404,
      message: "That rule is no longer in the contract.",
    });
    const user = userEvent.setup();
    await renderEditable();
    await user.click(screen.getByRole("button", { name: "Edit rule R1" }));
    const dialog = screen.getByRole("dialog");
    await user.type(
      within(dialog).getByRole("textbox", { name: "Rule" }),
      " Ever.",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Save change" }),
    );
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "That rule is no longer in the contract.",
    );
  });

  it("sends nothing when the dialog is cancelled", async () => {
    const user = userEvent.setup();
    const chat = await renderEditable();
    await user.click(screen.getByRole("button", { name: /Add use case/ }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(axios.post).not.toHaveBeenCalled();
    expect(chat.send).not.toHaveBeenCalled();
  });

  it("disables the actions for a viewer", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    await renderEditable();
    expect(screen.getByRole("button", { name: /Add rule/ })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Edit rule R1" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Remove rule R1" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Edit objective" }),
    ).toBeDisabled();
  });

  it("disables the actions while the builder is busy", async () => {
    await renderEditable({ chat: liveChat({ busy: true }) });
    expect(screen.getByRole("button", { name: /Add rule/ })).toBeDisabled();
  });

  it("disables the actions until the environment is ready", async () => {
    await renderEditable({ chat: liveChat({ live: false }) });
    expect(screen.getByRole("button", { name: /Add use case/ })).toBeDisabled();
  });
});

describe("Participants card", () => {
  // As the API serves them: a non-null channel and the tools each may use.
  const workers = [
    {
      id: "order_lookup",
      name: "Order-lookup worker",
      display_name: "Order-lookup worker",
      tools: ["get_order", "list_refunds", "update_order_status"],
      allowed_tools: ["get_order", "list_refunds"],
      tools_shown: ["get_order", "list_refunds"],
      binding: "separate",
      enforcement: "unknown",
      enforcement_label:
        "Not confirmed yet: no run has shown this participant's own calls",
    },
    {
      id: "refund",
      name: "Refund worker",
      display_name: "Refund worker",
      tools: ["list_refunds", "issue_refund"],
      allowed_tools: [],
      tools_shown: ["list_refunds", "issue_refund"],
      binding: "not_declared",
      enforcement: "not_enforced",
      enforcement_label:
        "Limits can't be enforced: this participant runs inside the app, so its calls can't be told apart",
    },
  ];

  it("lists each declared worker with its served channel and only the tools it may use", () => {
    renderPanel({ env: { ...env, workers } });
    const rows = screen.getAllByTestId("declared-worker");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("get_order")).toBeTruthy();
    expect(within(rows[0]).queryByText("update_order_status")).toBeNull();
    // No channel is claimed for a worker whose contract entry does not say.
    expect(rows[1]).not.toHaveTextContent(WORKERS_COPY.binding.shared);
    expect(rows[1]).toHaveTextContent(WORKERS_COPY.binding.not_declared);
  });

  it("calls them Participants, as the agent and the call drawers do, in product words", () => {
    renderPanel({ env: { ...env, workers } });
    expect(screen.getByText("Participants")).toBeInTheDocument();
    expect(screen.getByText("2 participants")).toBeInTheDocument();
    const rows = screen.getAllByTestId("declared-worker");
    expect(rows[0]).toHaveTextContent("Own connection");
    expect(rows[1]).toHaveTextContent("Connection not declared");
    expect(screen.queryByText(/channel/i)).toBeNull();
  });

  it("hides the workers card when the contract declares none", () => {
    renderPanel();
    expect(screen.queryByTestId("declared-workers")).toBeNull();
  });
});
