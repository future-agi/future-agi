import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../workspace.constants";
import {
  render as baseRender,
  fireEvent,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import { handleError } from "src/utils/queryErrorHandler";

const navigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});

vi.mock("notistack", async () => {
  const actual = await vi.importActual("notistack");
  return { ...actual, enqueueSnackbar: vi.fn() };
});
vi.mock("src/api/harness/releases", () => ({
  useHarnessAdaptationDesign: vi.fn(),
  approveHarnessAdaptation: vi.fn(),
  createHarnessAdaptation: vi.fn(),
  harnessAdaptationDesignKey: (id) => ["harness-adaptation-design", id],
}));

vi.mock("src/api/harness/harness", () => ({ cancelHarnessJob: vi.fn() }));

// The chat is the builder's own console; this page only places it.
vi.mock("../../../buildEnvironment/console/BuilderConsole", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ frozen, frozenReason }) => (
    <div>
      <div>Builder chat</div>
      {frozen && <div>{frozenReason}</div>}
    </div>
  ),
}));

const {
  useHarnessAdaptationDesign,
  approveHarnessAdaptation,
  createHarnessAdaptation,
} = await import("src/api/harness/releases");
const { cancelHarnessJob } = await import("src/api/harness/harness");
const { enqueueSnackbar } = await import("notistack");
const { default: ReviewTheDesign } = await import("../ReviewTheDesign");

const DESIGN = {
  state: "checking",
  failure: null,
  composition_id: null,
  agent: { name: "ShopMate", version: "v14" },
  world: {
    name: "retail",
    title: "Retail",
    summary: "An online clothing store.",
    channel: "voice",
    release: "sha256:ab",
    records: { orders: 38, customers: 12, drafts: 0 },
    tools: [
      { name: "get_order", description: "" },
      { name: "cancel_order", description: "" },
    ],
    rules: [
      { id: "verify_first", text: "Verify the owner first." },
      { id: "confirm_cancel", text: "Confirm before cancelling an order." },
    ],
    people: ["Gareth Hughes"],
  },
  suite: "retail_base",
  scenarios: [
    { key: "lookup", title: "Look up an order" },
    { key: "cancel", title: "Cancel an order" },
  ],
  fit: {
    agent: { name: "ShopMate", version: "v14" },
    agent_tools: [{ name: "order_details" }],
    rows: [
      { world: "get_order", agent: "order_details", kind: "mapped" },
      { world: "cancel_order", agent: null, kind: "missing" },
    ],
    platform_actions: [],
    total: 2,
    unmeasured: [{ key: "cancel", title: "Cancel an order" }],
  },
  conflicts: {
    checked: true,
    conflicts: [
      {
        rule: "confirm_cancel",
        policy: "Confirm before cancelling an order.",
        agent: "Cancel straight away.",
      },
    ],
  },
  check: null,
};

const CHAT = { turns: [], running: false, send: vi.fn() };

const render = (props = {}) => {
  // The app's own mutation cache handler, which toasts what no page reports.
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>
      <ReviewTheDesign jobId="adapt-job" chat={CHAT} {...props} />
    </QueryClientProvider>,
  );
};

const approve = () => screen.getByRole("button", { name: "Approve and build" });

beforeEach(() => {
  navigate.mockReset();
  enqueueSnackbar.mockReset();
  approveHarnessAdaptation.mockReset();
  cancelHarnessJob.mockReset();
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: true,
    canRun: true,
  });
  useHarnessAdaptationDesign.mockReset();
  useHarnessAdaptationDesign.mockReturnValue({ data: DESIGN, isError: false });
});

describe("Review the design", () => {
  it.each(["checking", "awaiting_approval", "ready"])(
    "inspects an automatic job in state %s without opening another approval or chat",
    (state) => {
      useHarnessAdaptationDesign.mockReturnValue({
        data: { ...DESIGN, state },
        isError: false,
      });
      render({ automatic: true });
      expect(screen.getByText("Adaptation")).toBeVisible();
      expect(
        screen.getByText(/scenario execution proceed automatically/),
      ).toBeVisible();
      expect(
        screen.queryByRole("button", { name: "Approve and build" }),
      ).toBeNull();
      expect(screen.queryByText("Builder chat")).toBeNull();
      expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
      fireEvent.click(
        screen.getAllByRole("button", { name: "Back to run" })[0],
      );
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/adapt-job?tab=runs",
      );
      expect(approveHarnessAdaptation).not.toHaveBeenCalled();
      expect(cancelHarnessJob).not.toHaveBeenCalled();
    },
  );

  it("opens at once with the design read from the ready world, still checking", () => {
    render();

    expect(screen.getByText("Retail · ShopMate")).toBeInTheDocument();
    expect(screen.getByText("Checking")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
    expect(screen.queryByText("Instructions not checked yet")).toBeNull();
    expect(screen.getByText("Builder chat")).toBeInTheDocument();
    expect(
      screen.getByText(
        "2 records · 2 tools · 2 rules · 2 scenarios. Nothing is built until you approve.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("What the design is built from"),
    ).toBeInTheDocument();
    expect(screen.getByText("An online clothing store.")).toBeInTheDocument();
    expect(screen.getByText("The ready world")).toBeInTheDocument();
    expect(screen.getByText("Voice")).toBeInTheDocument();
    expect(screen.getByText("ShopMate · v14")).toBeInTheDocument();
    for (const row of ["Records", "Tools", "Rules", "People", "Scenarios"]) {
      expect(
        screen.getByRole("button", { name: new RegExp(`^${row}`) }),
      ).toHaveAttribute("aria-expanded", "false");
    }
    // Nothing to approve until the mapping has been checked on every case.
    expect(approve()).toBeDisabled();
  });

  it("lists the pairing, the conflicts and the cases it can't measure", () => {
    render();

    fireEvent.click(screen.getByRole("button", { name: /^Tools/ }));
    fireEvent.click(screen.getByRole("button", { name: /^Rules/ }));
    fireEvent.click(screen.getByRole("button", { name: /^Scenarios/ }));

    expect(screen.getByText("order_details")).toBeInTheDocument();
    expect(screen.getByText("Not available")).toBeInTheDocument();
    expect(
      screen.getByText("ShopMate's instructions say: “Cancel straight away.”"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/1 of 2 measurable with ShopMate\./),
    ).toBeInTheDocument();
    expect(screen.getByText("Not measurable")).toBeInTheDocument();
  });

  it("approves and builds once every case has been checked", async () => {
    useHarnessAdaptationDesign.mockReturnValue({
      data: {
        ...DESIGN,
        state: "awaiting_approval",
        check: {
          mapped: [{ agent_tool: "order_details", steps: ["get_order"] }],
          unscorable: [],
          total: 2,
          scorable: 2,
        },
      },
      isError: false,
    });
    approveHarnessAdaptation.mockResolvedValue({ id: "adapt-job" });
    render();

    expect(screen.getByText("Awaiting approval")).toBeInTheDocument();
    fireEvent.click(approve());

    await waitFor(() =>
      expect(approveHarnessAdaptation).toHaveBeenCalledWith("adapt-job"),
    );
    fireEvent.click(screen.getByRole("button", { name: /^Scenarios/ }));
    // The check's findings replace the pairing's estimate.
    expect(
      screen.getByText(/2 of 2 measurable with ShopMate\./),
    ).toBeInTheDocument();
  });

  it("cancels the adaptation and goes back to the environments", async () => {
    cancelHarnessJob.mockResolvedValue({});
    render();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(cancelHarnessJob).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Stop adaptation" }));

    await waitFor(() => expect(navigate).toHaveBeenCalled());
    // The cancel's reason is a code the contract checks, so no free text is sent.
    expect(cancelHarnessJob.mock.calls[0]).toEqual(["adapt-job"]);
  });

  it("says once why the adaptation can't be stopped", async () => {
    cancelHarnessJob.mockRejectedValue({
      message: "This adaptation already finished.",
      result: "This adaptation already finished.",
      statusCode: 409,
    });
    render();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop adaptation" }));

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "This adaptation already finished.",
        { variant: "error" },
      ),
    );
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(navigate).not.toHaveBeenCalled();
  });

  it("keeps an adaptation whose cancel isn't confirmed", async () => {
    render();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Close dialog" }));

    await waitFor(() =>
      expect(screen.queryByText("Stop this adaptation?")).toBeNull(),
    );
    expect(cancelHarnessJob).not.toHaveBeenCalled();
  });

  it("locks Approve and Cancel for someone who can't edit, and says why", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    useHarnessAdaptationDesign.mockReturnValue({
      data: { ...DESIGN, state: "awaiting_approval" },
      isError: false,
    });
    render();

    for (const [control, reason] of [
      [approve(), WORKSPACE_COPY.viewer.approve],
      [
        screen.getByRole("button", { name: "Cancel" }),
        WORKSPACE_COPY.viewer.cancel,
      ],
    ]) {
      expect(control).toBeDisabled();
      const lock = control.closest("span[tabindex]");
      await userEvent.hover(lock);
      await waitFor(() =>
        expect(screen.getByRole("tooltip")).toHaveTextContent(reason),
      );
      await userEvent.unhover(lock);
      await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    }
  });

  it("says when the design can't be loaded", () => {
    useHarnessAdaptationDesign.mockReturnValue({
      data: undefined,
      isError: true,
      error: new Error("adaptation not found"),
      refetch: vi.fn(),
    });
    render();

    expect(screen.getByText("Couldn't load the design")).toBeInTheDocument();
  });

  it("cancels an adaptation whose design can't be loaded", async () => {
    useHarnessAdaptationDesign.mockReturnValue({
      data: undefined,
      isError: true,
      error: new Error("adaptation not found"),
      refetch: vi.fn(),
    });
    cancelHarnessJob.mockResolvedValue({});
    render({ job: { status: { stage: "running" } } });

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(cancelHarnessJob).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Stop adaptation" }));

    await waitFor(() => expect(navigate).toHaveBeenCalled());
    // The cancel's reason is a code the contract checks, so no free text is sent.
    expect(cancelHarnessJob.mock.calls[0]).toEqual(["adapt-job"]);
  });

  it("keeps the design up when a later read of it fails", () => {
    useHarnessAdaptationDesign.mockReturnValue({
      data: DESIGN,
      isError: true,
      error: new Error("timeout"),
      refetch: vi.fn(),
    });
    render();

    expect(screen.getByText("What the design is built from")).toBeVisible();
    expect(screen.queryByText("Couldn't load the design")).toBeNull();
  });

  it("says the agent's instructions haven't been checked rather than showing no conflicts", () => {
    useHarnessAdaptationDesign.mockReturnValue({
      data: { ...DESIGN, conflicts: { checked: false, conflicts: [] } },
      isError: false,
    });
    render();

    expect(
      screen.getByText("Instructions not checked yet"),
    ).toBeInTheDocument();
  });

  it("says why a finished adaptation made no environment", () => {
    useHarnessAdaptationDesign.mockReturnValue({
      data: { ...DESIGN, state: "ready", composition_id: null },
      isError: false,
    });
    render({
      job: {
        status: { stage: "completed" },
        job: {
          metadata: {
            adaptation_result: {
              composition_id: null,
              mode: "conversation_only",
              compose: {
                code: "compose_unsupported",
                message: "the agent reaches no environment tool",
              },
            },
          },
        },
      },
    });

    expect(screen.getByText("No environment was made")).toBeInTheDocument();
    expect(
      screen.getByText("the agent reaches no environment tool"),
    ).toBeInTheDocument();
    expect(screen.getByText("Completed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  });
});

const RECOVERY = {
  ...DESIGN,
  state: "needs_input",
  ready_environment_id: "ready-bank",
  recovery: {
    reason: "The combined tool cannot lock a card without opening a dispute.",
    proved: 10,
    unscorable: 88,
    failed: [
      {
        scenario_key: "lock-only",
        reason: "No transaction belongs to this customer.",
      },
    ],
  },
};

it("shows real proof blockers and opens the ready picker only after cancelling the old attempt", async () => {
  useHarnessAdaptationDesign.mockReturnValue({ data: RECOVERY });
  cancelHarnessJob.mockResolvedValue({});
  render();
  expect(
    screen.getByText("The adaptation needs your input"),
  ).toBeInTheDocument();
  expect(
    screen.getByText(
      "10 proved · 1 failed · 88 outside this agent's tool scope",
    ),
  ).toBeInTheDocument();
  expect(screen.getByText(/Lock only: No transaction/)).toBeInTheDocument();
  expect(approve()).toBeDisabled();
  fireEvent.click(
    screen.getByRole("button", { name: "Change mapping or agent" }),
  );
  await waitFor(() =>
    expect(cancelHarnessJob).toHaveBeenCalledWith("adapt-job"),
  );
  await waitFor(() =>
    expect(navigate).toHaveBeenCalledWith(
      expect.stringContaining("?build=world%3Aready-bank%3Astart"),
    ),
  );
  expect(approveHarnessAdaptation).not.toHaveBeenCalled();
});

it("does not show zero proof counts for an unproved revised binding", () => {
  useHarnessAdaptationDesign.mockReturnValue({
    data: {
      ...RECOVERY,
      recovery: {
        ...RECOVERY.recovery,
        proof_checked: false,
        proved: 0,
        unscorable: 0,
        failed: [],
      },
    },
  });
  render();
  expect(
    screen.getByText("This binding has no completed proof yet."),
  ).toBeInTheDocument();
  expect(screen.queryByText(/0 proved/)).not.toBeInTheDocument();
  expect(approve()).toBeDisabled();
});

it("does not navigate or reuse an active attempt if cancelling fails", async () => {
  useHarnessAdaptationDesign.mockReturnValue({ data: RECOVERY });
  cancelHarnessJob.mockRejectedValue(new Error("Cannot cancel"));
  render();
  fireEvent.click(
    screen.getByRole("button", { name: "Change mapping or agent" }),
  );
  await waitFor(() => expect(cancelHarnessJob).toHaveBeenCalled());
  expect(navigate).not.toHaveBeenCalled();
  expect(approve()).toBeDisabled();
});

it("allows a new attempt after the person chose to revise in chat", async () => {
  useHarnessAdaptationDesign.mockReturnValue({
    data: {
      ...RECOVERY,
      state: "failed",
      recovery: null,
      failure: {
        code: "adaptation_revision_requested",
        message: "Start a fresh adaptation.",
      },
    },
  });
  render();
  expect(
    screen.getByText("Ready to revise the mapping or agent"),
  ).toBeInTheDocument();
  fireEvent.click(
    screen.getByRole("button", { name: "Change mapping or agent" }),
  );
  await waitFor(() => expect(navigate).toHaveBeenCalled());
  expect(cancelHarnessJob).not.toHaveBeenCalled();
});

it("does not let viewers restart an adaptation", () => {
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: false,
    canRun: false,
  });
  useHarnessAdaptationDesign.mockReturnValue({ data: RECOVERY });
  render();
  expect(
    screen.getByRole("button", { name: "Change mapping or agent" }),
  ).toBeDisabled();
});

it("describes a user's cancellation as stopped rather than a builder failure", () => {
  useHarnessAdaptationDesign.mockReturnValue({
    data: {
      ...RECOVERY,
      state: "failed",
      recovery: null,
      failure: {
        code: "adaptation_declined",
        message: "The person cancelled.",
      },
    },
  });
  render({
    chat: {
      ...CHAT,
      frozen: true,
      frozenReason:
        "This run has no saved workspace to restore, so chat isn't available.",
    },
  });
  expect(screen.getByText("Adaptation cancelled")).toBeInTheDocument();
  expect(screen.getByText("No environment was made.")).toBeInTheDocument();
  expect(screen.getByText("Cancelled")).toBeInTheDocument();
  expect(screen.queryByText("Failed")).not.toBeInTheDocument();
  expect(screen.queryByText("The person cancelled.")).not.toBeInTheDocument();
  expect(
    screen.getByText("Adaptation cancelled, so chat is closed."),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Change mapping or agent" }),
  ).toBeInTheDocument();
});

it("keeps a builder failure red and its own chat reason", () => {
  useHarnessAdaptationDesign.mockReturnValue({
    data: {
      ...RECOVERY,
      state: "failed",
      recovery: null,
      failure: { code: "binding_unproved", message: "Not proved." },
    },
  });
  render({
    chat: { ...CHAT, frozen: true, frozenReason: "No saved workspace." },
  });
  expect(screen.getByText("The adaptation failed")).toBeInTheDocument();
  expect(screen.getByText("No saved workspace.")).toBeInTheDocument();
  expect(screen.queryByText("Cancelled")).not.toBeInTheDocument();
});

// TH-14896: a builder that stalled ends the adaptation; the page says why and can start it again.
const STALLED = {
  ...RECOVERY,
  state: "failed",
  recovery: null,
  failure: {
    code: "build_stalled",
    message: "The build made no progress in three turns, so it stopped",
  },
  retry: {
    suite_id: "suite-1",
    agent_version_id: "version-1",
    name: "Internal knowledge · shadow-rl-agent",
    mode: "review",
    pairing: { slack_send_message: "post_reply" },
  },
};

it("shows a failed adaptation's reason and retries it with the same agent and pairing", async () => {
  useHarnessAdaptationDesign.mockReturnValue({ data: STALLED });
  createHarnessAdaptation.mockReset();
  createHarnessAdaptation.mockResolvedValue({ job: { job_id: "adapt-job-2" } });
  render();

  expect(screen.getByText("The adaptation failed")).toBeInTheDocument();
  expect(
    screen.getByText(
      "The build made no progress in three turns, so it stopped",
    ),
  ).toBeInTheDocument();
  expect(screen.getByText("Failed")).toBeInTheDocument();
  expect(screen.queryByText("Checking")).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Retry" }));

  await waitFor(() =>
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/adapt-job-2",
    ),
  );
  expect(createHarnessAdaptation).toHaveBeenCalledWith({
    ...STALLED.retry,
    idempotency_key: "retry:adapt-job",
  });
});

it.each([
  {
    action: "cancel",
    design: DESIGN,
    request: cancelHarnessJob,
    press: () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      fireEvent.click(screen.getByRole("button", { name: "Stop adaptation" }));
    },
  },
  {
    action: "change of mapping",
    design: RECOVERY,
    request: cancelHarnessJob,
    press: () =>
      fireEvent.click(
        screen.getByRole("button", { name: "Change mapping or agent" }),
      ),
  },
  {
    action: "retry",
    design: STALLED,
    request: createHarnessAdaptation,
    press: () => fireEvent.click(screen.getByRole("button", { name: "Retry" })),
  },
])(
  "doesn't move someone who left before the $action was answered",
  async ({ design, request, press }) => {
    useHarnessAdaptationDesign.mockReturnValue({ data: design });
    let answer;
    request.mockReset();
    request.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { unmount } = render();
    press();
    await waitFor(() => expect(request).toHaveBeenCalled());

    unmount();
    answer({ job: { job_id: "adapt-job-2" } });
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });

    expect(navigate).not.toHaveBeenCalled();
  },
);

it("offers no Retry to someone who can't edit", () => {
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: false,
    canRun: false,
  });
  useHarnessAdaptationDesign.mockReturnValue({ data: STALLED });
  render();
  expect(
    screen.queryByRole("button", { name: "Retry" }),
  ).not.toBeInTheDocument();
});
