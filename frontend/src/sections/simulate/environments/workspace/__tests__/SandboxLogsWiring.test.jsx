import { useState } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, userEvent } from "src/utils/test-utils";

const logHooks = vi.hoisted(() => ({
  run: vi.fn(),
  trial: vi.fn(),
  environment: vi.fn(),
  scan: vi.fn(),
  agentVersion: vi.fn(),
  fixRun: vi.fn(),
  download: vi.fn(),
}));

vi.mock("src/api/simulate-environments/sandboxLogs", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRunSandboxLogs: (...args) => logHooks.run(...args),
    useTrialSandboxLogs: (...args) => logHooks.trial(...args),
    useEnvironmentBuildLogs: (...args) => logHooks.environment(...args),
    useAgentScanLogs: (...args) => logHooks.scan(...args),
    useAgentVersionPreflightLogs: (...args) => logHooks.agentVersion(...args),
    useFixRunSandboxLogs: (...args) => logHooks.fixRun(...args),
    downloadSandboxLog: (...args) => logHooks.download(...args),
  };
});

vi.mock("src/api/simulate-environments/retryBuild", () => ({
  useRetryBuild: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/api/simulate-environments/codingAgent", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useCodingAgentAttemptsEnabled: () => false,
  };
});

const { default: RunLogsTab } = await import("../runs/detail/RunLogsTab");
const { default: AgentLogsPane } = await import("../runs/detail/AgentLogsPane");
const { default: ChatTranscriptPane } = await import(
  "../runs/detail/ChatTranscriptPane"
);
const { default: TranscriptView } = await import(
  "src/components/VoiceDetailDrawerV2/TranscriptView"
);
const { default: BuildStrip } = await import("../designReview/BuildStrip");
const { default: BuildStoppedStrip } = await import("../BuildStoppedStrip");
const { default: ForkMenu } = await import("../ForkMenu");
const { default: EpochMoreMenu } = await import(
  "../improvements/EpochMoreMenu"
);
const { default: EpochEnding } = await import("../improvements/EpochEnding");
const { default: FixFinishedView } = await import(
  "../improvements/FixFinishedView"
);
const { AgentDetails, FoundAgents } = await import(
  "src/sections/agent-playground/connect/ConnectAgentSteps"
);
const { default: SideDrawer } = await import("../../components/SideDrawer");
const { PreflightReport } = await import("../agents/PreflightStatus");

function sampleLog(overrides = {}) {
  return {
    kind: "run",
    title: "Run 1",
    available: true,
    live: false,
    outcome: "failed",
    sandbox: {
      id: "sbx-42",
      cpu: 2,
      memoryGb: 4,
      startedAt: 1700000000000,
      endedAt: 1700000010000,
      exitCode: 1,
      keptDays: 30,
    },
    host: { kind: "sandbox", label: "Sandbox" },
    span: { world: "w1" },
    trialSpans: {
      "call-1#0": {
        world: "w1",
        title: "Refund request",
        callExecutionId: "call-1",
      },
      "call-2#0": {
        world: "w2",
        title: "Cancel order",
        callExecutionId: "call-2",
      },
    },
    steps: [
      {
        id: "trial",
        label: "Run trials",
        status: "failed",
        ms: 5000,
        lines: [
          {
            id: "l-1",
            t: 1000,
            level: "info",
            source: "world",
            text: "Starting world w1",
            world: "w1",
            trialKey: "call-1#0",
          },
          {
            id: "l-err",
            t: 2500,
            level: "error",
            source: "agent",
            text: "RuntimeError: tool timeout",
            world: "w1",
            trialKey: "call-1#0",
            turn: 1,
          },
          {
            id: "l-2",
            t: 4000,
            level: "info",
            source: "world",
            text: "Starting world w2",
            world: "w2",
            trialKey: "call-2#0",
          },
        ],
      },
    ],
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  const emptyQuery = { data: null, isLoading: false, error: null };
  logHooks.run.mockReturnValue(emptyQuery);
  logHooks.trial.mockReturnValue(emptyQuery);
  logHooks.environment.mockReturnValue(emptyQuery);
  logHooks.scan.mockReturnValue(emptyQuery);
  logHooks.agentVersion.mockReturnValue(emptyQuery);
  logHooks.fixRun.mockReturnValue(emptyQuery);
});

describe("RunLogsTab wiring", () => {
  it("renders host explanation line, world & scenario filters, and opens selected scenario", async () => {
    const user = userEvent.setup();
    const onOpenTrial = vi.fn();
    logHooks.run.mockReturnValue({
      data: sampleLog({ host: { kind: "platform", label: "Retell" } }),
      isLoading: false,
      error: null,
    });

    render(
      <RunLogsTab
        executionId="exec-1"
        isRunning={false}
        tasks={[
          { id: "call-1", scenario: "Refund request" },
          { id: "call-2", scenario: "Cancel order" },
        ]}
        onOpenTrial={onOpenTrial}
      />,
    );

    expect(
      screen.getByText(
        "Your agent runs on Retell. Its own logs stay there; this covers the worlds and every call to it.",
      ),
    ).toBeInTheDocument();

    // World select appears because there are 2 worlds (w1, w2).
    expect(screen.getByText("All worlds")).toBeInTheDocument();
    // Scenario select starts on All scenarios, so Open scenario is hidden.
    expect(screen.queryByRole("button", { name: "Open scenario" })).toBeNull();

    // Pick a scenario -> Open scenario appears and calls onOpenTrial with its callExecutionId.
    await user.click(screen.getByText("All scenarios"));
    await user.click(screen.getByRole("option", { name: "Refund request" }));
    const openBtn = screen.getByRole("button", { name: "Open scenario" });
    await user.click(openBtn);
    expect(onOpenTrial).toHaveBeenCalledWith("call-1");
  });

  it("offers no scenario filter when a finished run has no log lines", () => {
    logHooks.run.mockReturnValue({
      data: { scope: "run", available: false, steps: [] },
      isLoading: false,
      error: null,
    });
    render(
      <RunLogsTab
        executionId="exec-1"
        isRunning={false}
        tasks={[
          { id: "call-1", scenario: "Refund request" },
          { id: "call-2", scenario: "Cancel order" },
        ]}
      />,
    );
    expect(
      screen.getByText("This run hasn't started a sandbox yet."),
    ).toBeInTheDocument();
    expect(screen.queryByText("All scenarios")).toBeNull();
  });

  it("drops 0-line steps, clears stale error counts on scenario filter, and hides Open scenario without a callExecutionId", async () => {
    const user = userEvent.setup();
    const onOpenTrial = vi.fn();
    logHooks.run.mockReturnValue({
      data: sampleLog({
        trialSpans: {
          "call-1#0": {
            world: "w1",
            title: "Refund request",
            callExecutionId: "call-1",
          },
          "orphan#0": {
            world: "w2",
            title: "Unlinked span",
            callExecutionId: null,
          },
        },
        steps: [
          {
            id: "step-a",
            label: "Scenario A step",
            status: "failed",
            ms: 3000,
            errorCount: 2,
            summary: "Scenario A crashed",
            lines: [
              {
                id: "a-err",
                t: 1000,
                level: "error",
                source: "agent",
                text: "Scenario A error",
                world: "w1",
                trialKey: "call-1#0",
              },
            ],
          },
          {
            id: "step-b",
            label: "Scenario B step",
            status: "done",
            ms: 2000,
            errorCount: 3,
            summary: "Stale summary",
            lines: [
              {
                id: "b-ok",
                t: 2000,
                level: "info",
                source: "world",
                text: "Scenario B ok",
                world: "w2",
                trialKey: "call-2#0",
              },
            ],
          },
        ],
      }),
      isLoading: false,
      error: null,
    });

    render(
      <RunLogsTab
        executionId="exec-filter"
        isRunning={false}
        tasks={[
          { id: "call-1", scenario: "Refund request" },
          { id: "call-2", scenario: "Cancel order" },
        ]}
        onOpenTrial={onOpenTrial}
      />,
    );

    // Filter to Scenario B -> Scenario A step is dropped and stale errorCount (3) is cleared.
    await user.click(screen.getByText("All scenarios"));
    await user.click(screen.getByRole("option", { name: "Cancel order" }));
    expect(screen.queryByText("Scenario A step")).toBeNull();
    expect(screen.queryByText("3 errors")).toBeNull();
    expect(screen.getByText("Scenario B ok")).toBeInTheDocument();

    // Filter to unlinked span with 0 lines and no callExecutionId -> contextual empty copy, no Open scenario button.
    await user.click(screen.getByText("Cancel order"));
    await user.click(screen.getByRole("option", { name: "Unlinked span" }));
    expect(screen.getByText("No lines for this scenario.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open scenario" })).toBeNull();
  });

  it("renders empty copy when run has not started a sandbox yet", () => {
    logHooks.run.mockReturnValue({ data: null, isLoading: false, error: null });
    render(<RunLogsTab executionId="exec-empty" isRunning={false} />);
    expect(
      screen.getByText("This run hasn't started a sandbox yet."),
    ).toBeInTheDocument();
  });

  it("wires Load more from useRunSandboxLogs through to LogViewer", async () => {
    const user = userEvent.setup();
    const loadMore = vi.fn();
    logHooks.run.mockReturnValue({
      data: sampleLog({
        truncated: true,
        returnedEntries: 3,
        totalEntries: 20,
        nextCursor: "next-1",
      }),
      isLoading: false,
      error: null,
      hasMore: true,
      loadingMore: false,
      loadMore,
    });
    render(<RunLogsTab executionId="exec-paged" isRunning={false} />);
    await user.click(screen.getByRole("button", { name: "Load more" }));
    expect(loadMore).toHaveBeenCalledTimes(1);
  });
});

describe("AgentLogsPane & turn markers wiring", () => {
  it("renders world + host note and infraFailed excerpt without raw sandbox ID", () => {
    const log = sampleLog({
      kind: "trial",
      host: { kind: "platform", label: "Vapi" },
      span: { world: "w1" },
    });
    render(<AgentLogsPane trialLog={log} infraFailed />);
    expect(
      screen.getByText("world w1 · Its own logs stay in Vapi."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/sbx-42/)).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy debug details" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("log-excerpt")).toBeInTheDocument();
  });

  it("renders honest 'Error in log' marker ONLY on agent turns present in errorTurns in ChatTranscriptPane", async () => {
    const user = userEvent.setup();
    const onOpenLogLine = vi.fn();
    render(
      <ChatTranscriptPane
        turns={[
          { role: "customer", text: "Hi, I need help." },
          { role: "agent", text: "Sure, checking now." },
          { role: "customer", text: "Order 1042." },
          { role: "agent", text: "Something went wrong." },
        ]}
        participants={[]}
        hasCustomer
        errorTurns={{ 1: "l-err" }}
        onOpenLogLine={onOpenLogLine}
      />,
    );

    const markers = screen.getAllByRole("button", { name: "Error in log" });
    expect(markers).toHaveLength(1);
    await user.click(markers[0]);
    expect(onOpenLogLine).toHaveBeenCalledWith("l-err");
  });

  it("renders honest 'Error in log' marker ONLY on assistant turns present in errorTurns in Voice TranscriptView", async () => {
    const user = userEvent.setup();
    const onOpenLogLine = vi.fn();
    render(
      <TranscriptView
        transcript={[
          { speaker_role: "user", message: "Hello" },
          { speaker_role: "assistant", message: "First reply" },
          { speaker_role: "user", message: "Refund please" },
          { speaker_role: "assistant", message: "Error occurred" },
        ]}
        errorTurns={{ 1: "l-err" }}
        onOpenLogLine={onOpenLogLine}
      />,
    );

    const markers = screen.getAllByRole("button", { name: "Error in log" });
    expect(markers).toHaveLength(1);
    await user.click(markers[0]);
    expect(onOpenLogLine).toHaveBeenCalledWith("l-err");
  });
});

describe("BuildStrip & BuildStoppedStrip & ForkMenu wiring", () => {
  it("renders Logs button in BuildStrip when onOpenLogs is provided", async () => {
    const user = userEvent.setup();
    const onOpenLogs = vi.fn();
    render(
      <BuildStrip
        name="Support Env"
        step={{ no: 3, phase: "build", label: "Building tools" }}
        onOpenLogs={onOpenLogs}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Logs" }));
    expect(onOpenLogs).toHaveBeenCalledTimes(1);
  });

  it("renders LogExcerpt and View full log inside BuildStoppedStrip Show details, falling back to raw text", async () => {
    const user = userEvent.setup();
    const onOpenLogs = vi.fn();
    const { rerender } = render(
      <BuildStoppedStrip
        envId="env-1"
        status={{
          stage: "failed",
          retry_from: "start",
          failure: {
            stage: "understanding_agent",
            code: "infra_timeout",
            message: "Sandbox timed out",
          },
        }}
        step={{ no: 2, phase: "agent", label: "Understanding agent" }}
        buildLog={sampleLog({ kind: "build" })}
        onOpenLogs={onOpenLogs}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Show details" }));
    expect(screen.getByTestId("log-excerpt")).toHaveTextContent(
      "RuntimeError: tool timeout",
    );
    await user.click(screen.getByRole("button", { name: "View full log" }));
    expect(onOpenLogs).toHaveBeenCalledTimes(1);

    // Without structured buildLog, never falls back to raw failure.message; only shows safe public_failure copy.
    rerender(
      <BuildStoppedStrip
        envId="env-1"
        status={{
          stage: "failed",
          retry_from: "start",
          public_failure: {
            attribution: "user_actionable",
            code: "lockfile_out_of_sync",
            title: "Your repo needs a change",
            message: "package-lock.json doesn't match package.json.",
            actions: ["edit_source", "retry"],
          },
          failure: {
            stage: "understanding_agent",
            code: "legacy_error",
            message: "Traceback: raw internal secret sk-12345678901234567890",
          },
        }}
        step={{ no: 2, phase: "agent", label: "Understanding agent" }}
        buildLog={null}
        onOpenLogs={onOpenLogs}
      />,
    );
    expect(screen.getByTestId("log-excerpt")).toHaveTextContent(
      "Build log · Understanding agent (step 2 of 12)",
    );
    expect(screen.getByTestId("log-excerpt")).toHaveTextContent(
      "package-lock.json doesn't match package.json.",
    );
    expect(screen.getByTestId("log-excerpt")).not.toHaveTextContent(
      "Traceback",
    );
    expect(screen.getByTestId("log-excerpt")).not.toHaveTextContent(
      "sk-123456",
    );
  });

  it("shows Build log in ForkMenu even when onDelete is omitted (viewer access)", async () => {
    const user = userEvent.setup();
    const onOpenBuildLog = vi.fn();
    render(<ForkMenu onOpenBuildLog={onOpenBuildLog} buildLogMeta="v3" />);

    await user.click(screen.getByRole("button", { name: "More actions" }));
    const item = screen.getByRole("menuitem", { name: /Build log/ });
    expect(item).toHaveTextContent("What the last build ran");
    expect(item).toHaveTextContent("v3");
    expect(screen.queryByRole("menuitem", { name: /Delete/ })).toBeNull();
    await user.click(item);
    expect(onOpenBuildLog).toHaveBeenCalledTimes(1);
  });
});

describe("Agent Connect scan & PreflightStatus wiring", () => {
  it("renders Logs link in FoundAgents when scanId is provided", () => {
    render(
      <FoundAgents
        scan={{
          status: "completed",
          agents: [{ name: "Support", subfolder: "" }],
        }}
        scanId="scan-123"
        sourceLabel="acme/support @ main"
        picked={null}
        onPick={vi.fn()}
        onManual={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: "Logs" })).toBeInTheDocument();
  });

  it("returns from the scan logs to the connect drawer with the name still filled", async () => {
    const user = userEvent.setup();
    logHooks.scan.mockReturnValue({
      data: sampleLog({ kind: "scan", title: "Code scan" }),
      isLoading: false,
      error: null,
    });
    function ConnectDrawer() {
      const [name, setName] = useState("");
      return (
        <SideDrawer open onClose={vi.fn()} hideClose>
          <AgentDetails
            name={name}
            onName={setName}
            envNames={[]}
            values={{}}
            onValue={vi.fn()}
            extra={[]}
            onExtra={vi.fn()}
          />
          <FoundAgents
            scan={{ status: "running" }}
            scanId="scan-123"
            sourceLabel="Uploaded folder"
            picked={null}
            onPick={vi.fn()}
            onManual={vi.fn()}
          />
        </SideDrawer>
      );
    }
    render(<ConnectDrawer />);

    await user.type(screen.getByPlaceholderText("Support agent"), "Billing");
    await user.click(screen.getByRole("button", { name: "Logs" }));

    const header = await screen.findByTestId("logs-drawer-header");
    expect(within(header).getByText("Code scan")).toBeInTheDocument();
    expect(
      within(header).getByRole("button", { name: "Close logs" }),
    ).toBeInTheDocument();

    await user.click(
      within(header).getByRole("button", { name: "Back to connect agent" }),
    );

    expect(screen.queryByTestId("logs-drawer-header")).not.toBeInTheDocument();
    expect(screen.getByPlaceholderText("Support agent")).toHaveValue("Billing");
    expect(screen.getByRole("button", { name: "Logs" })).toBeInTheDocument();
  });

  it("renders Logs button and failure LogExcerpt in PreflightReport when agentId and versionId are provided", async () => {
    const user = userEvent.setup();
    logHooks.agentVersion.mockReturnValue({
      data: {
        kind: "check",
        title: "Connection check",
        available: true,
        live: false,
        outcome: "failed",
        sandbox: { id: "sbx-preflight" },
        steps: [
          {
            id: "start",
            label: "Start the agent",
            status: "failed",
            lines: [
              {
                id: "pf-1",
                t: 1000,
                level: "error",
                source: "agent",
                text: "ImportError: missing sdk",
              },
            ],
          },
        ],
      },
      isLoading: false,
      error: null,
    });

    render(
      <PreflightReport
        agentId="agent-1"
        versionId="ver-7"
        status="failed"
        versionLabel="v7"
        fetchExcerpt
        report={{
          checks: [
            {
              id: "start",
              label: "Start agent",
              status: "failed",
              missing: [],
            },
          ],
        }}
      />,
    );

    expect(screen.getByTestId("log-excerpt")).toHaveTextContent(
      "ImportError: missing sdk",
    );
    await user.click(screen.getByRole("button", { name: "Logs" }));
    expect(
      screen.getByRole("button", { name: "Copy debug details" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("sbx-preflight")).not.toBeInTheDocument();
  });
});

describe("Epoch / Improvements wiring", () => {
  it("renders Logs item in EpochMoreMenu and calls onOpenLogs", async () => {
    const user = userEvent.setup();
    const onOpenLogs = vi.fn();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <EpochMoreMenu
          fix={{ id: "fix-1", state: "running", number: 4 }}
          onOpenLogs={onOpenLogs}
        />
      </QueryClientProvider>,
    );
    await user.click(screen.getByRole("button", { name: "More actions" }));
    const menu = screen.getByRole("menu");
    const logsItem = within(menu).getByRole("menuitem", { name: /Logs/ });
    expect(logsItem).toHaveTextContent("What the engine did in its sandbox.");
    await user.click(logsItem);
    expect(onOpenLogs).toHaveBeenCalledTimes(1);
  });

  it("renders LogExcerpt in EpochEnding when fixLog is provided", async () => {
    const user = userEvent.setup();
    const onOpenLogs = vi.fn();
    render(
      <EpochEnding
        label="Epoch 2 · Failed"
        sentence="Stopped on our side."
        fixLog={sampleLog({ kind: "engine" })}
        onOpenLogs={onOpenLogs}
      />,
    );
    expect(screen.getByTestId("log-excerpt")).toHaveTextContent(
      "Error in this trial",
    );
    expect(screen.queryByTestId("log-excerpt-detail")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Show error" }));
    expect(screen.getByTestId("log-excerpt-detail")).toHaveTextContent(
      "RuntimeError: tool timeout",
    );
    await user.click(screen.getByRole("button", { name: "View full log" }));
    expect(onOpenLogs).toHaveBeenCalledTimes(1);
  });

  it("renders Logs tab in FixFinishedView and displays LogViewer when active", () => {
    logHooks.fixRun.mockReturnValue({
      data: sampleLog({ kind: "engine", title: "Epoch 5" }),
      isLoading: false,
      error: null,
    });
    render(
      <FixFinishedView
        fix={{
          id: "fix-5",
          number: 5,
          state: "no_improvement",
          candidates: [],
          environment_id: "env-1",
        }}
        tab="logs"
        onTab={vi.fn()}
        renderTab={() => null}
      />,
    );
    expect(screen.getByRole("tab", { name: "Logs" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText("Run trials")).toBeInTheDocument();
  });
});
