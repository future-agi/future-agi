import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { SnackbarProvider } from "notistack";

import {
  BLOCKED_BRIEFS,
  HELD_BACK_KEYS,
  SOURCE_RUN_ID,
  fixtureBlockedBrief,
  fixtureBrief,
} from "src/api/simulate-environments/__tests__/fixtures/codingAgent";
import type { BlockedCode } from "src/api/simulate-environments/__tests__/fixtures/codingAgent";
import type { AgentFixCodingAgentBriefApi } from "src/generated/api-contracts/api.schemas";

const RUNNING_FIX_ID = "88888888-8888-4888-8888-888888888888";

// The brief route, answered from the fixtures; anything else is a bug.
const api = vi.hoisted(() => ({
  brief: null as AgentFixCodingAgentBriefApi | null,
  briefStatus: 200,
  activeFixes: [] as Array<{
    id: string;
    environment_id: string;
    state: string;
  }>,
  get: vi.fn<
    (url: string, config?: { params?: unknown }) => Promise<{ data: unknown }>
  >(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  const routes = actual.endpoints.agentFixRuns;
  api.get.mockImplementation((url, config = {}) => {
    if (url === routes.codingAgentBrief()) {
      expect(config.params).toEqual({ source_run_id: SOURCE_RUN_ID });
      // The app's axios rejects with the body spread plus statusCode.
      if (api.briefStatus === 404) {
        return Promise.reject({ detail: "Not found", statusCode: 404 });
      }
      return Promise.resolve({ data: api.brief });
    }
    if (url === routes.list()) {
      return Promise.resolve({
        data: { results: api.activeFixes, count: api.activeFixes.length },
      });
    }
    return Promise.reject(new Error(`unexpected GET ${url}`));
  });
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const epochSocket = vi.hoisted(() => ({
  onEvent: null as ((msg: unknown) => void) | null,
}));
vi.mock("src/hooks/useEpochSocket", () => ({
  useEpochSocket: (opts: {
    enabled?: boolean;
    onEvent?: (msg: unknown) => void;
  }) => {
    epochSocket.onEvent = opts.enabled ? (opts.onEvent ?? null) : null;
    return { connected: Boolean(opts.enabled) };
  },
}));

const clipboard = vi.hoisted(() => ({
  copy: vi.fn(async (_text: unknown) => true),
}));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: clipboard.copy,
}));

const { default: CodingAgentBriefDrawer } = await import(
  "../CodingAgentBriefDrawer"
);
const { attemptsLine } = await import("../codingAgentBrief");
const { codingAgentPrompt } = await import(
  "src/api/simulate-environments/codingAgent"
);
const { invalidateCodingAgentBrief } = await import(
  "src/api/simulate-environments/codingAgentBriefKey"
);
const { refreshFixRuns } = await import(
  "src/api/simulate-environments/fixRuns"
);

const SETUP_URL = `${window.location.origin}/dashboard/settings/mcp-server`;

function renderDrawer(open = true) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const tree = (isOpen: boolean) => (
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <SnackbarProvider>
          <CodingAgentBriefDrawer
            open={isOpen}
            onClose={() => {}}
            sourceRunId={SOURCE_RUN_ID}
          />
        </SnackbarProvider>
      </QueryClientProvider>
    </MemoryRouter>
  );
  const view = render(tree(open));
  return {
    ...view,
    client,
    setOpen: (isOpen: boolean) => view.rerender(tree(isOpen)),
  };
}

const briefCalls = () =>
  api.get.mock.calls.filter(([url]) => url.includes("coding-agent-brief"));

beforeEach(() => {
  api.brief = fixtureBrief();
  api.briefStatus = 200;
  api.activeFixes = [
    {
      id: RUNNING_FIX_ID,
      environment_id: api.brief.environment.id,
      state: "running",
    },
  ];
  api.get.mockClear();
  clipboard.copy.mockClear();
  epochSocket.onEvent = null;
});

describe("Fix with your coding agent: the brief drawer", () => {
  it("shows cached brief immediately on reopen, revalidates before enabling Copy, and avoids open-drawer refetch storms on refreshFixRuns", async () => {
    const { setOpen, client } = renderDrawer(false);
    expect(briefCalls()).toHaveLength(0);
    setOpen(true);
    await screen.findByTestId("coding-agent-brief");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Copy brief" })).toBeEnabled(),
    );
    expect(briefCalls()).toHaveLength(1);

    // Close and reopen WITHOUT any prior invalidation (e.g. CLI/MCP attempt
    // submitted while drawer was closed): cached brief renders immediately with
    // no loading skeleton, refetchOnMount: "always" revalidates in the
    // background, Copy stays disabled until fresh, then enables with new count.
    setOpen(false);
    let resolveReopen!: (val: { data: unknown }) => void;
    api.get.mockImplementationOnce(
      () => new Promise((resolve) => { resolveReopen = resolve; }),
    );
    setOpen(true);
    expect(screen.getByTestId("coding-agent-brief")).toBeInTheDocument();
    expect(screen.queryByTestId("coding-agent-brief-loading")).toBeNull();
    expect(screen.getByRole("button", { name: "Copy brief" })).toBeDisabled();
    expect(briefCalls()).toHaveLength(2);

    resolveReopen({ data: fixtureBrief({ attempts: { used: 2, max: 4 } }) });
    expect(
      await screen.findByText(/this one has 2 left\./),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Copy brief" })).toBeEnabled(),
    );

    // While open, refreshFixRuns marks cache stale with refetchType: "none"
    // so progress ticks do not refetch-storm the open drawer.
    refreshFixRuns(client, api.brief!.environment.id);
    await new Promise((r) => setTimeout(r, 25));
    expect(briefCalls()).toHaveLength(2);

    // Direct invalidation while open refreshes the brief immediately.
    api.brief = fixtureBrief({ attempts: { used: 3, max: 4 } });
    await invalidateCodingAgentBrief(client, { sourceRunId: SOURCE_RUN_ID });
    await waitFor(() => expect(briefCalls()).toHaveLength(3));
    expect(
      await screen.findByText(/this one has 1 left\./),
    ).toBeInTheDocument();
  });

  it("hides stale brief and disables Copy when a background refetch fails", async () => {
    const { setOpen } = renderDrawer(true);
    await screen.findByTestId("coding-agent-brief");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Copy brief" })).toBeEnabled(),
    );

    setOpen(false);
    api.briefStatus = 404;
    setOpen(true);
    expect(
      await screen.findByText("Couldn't read the brief"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("coding-agent-brief")).toBeNull();
    expect(screen.getByRole("button", { name: "Copy brief" })).toBeDisabled();
  });

  it("shows the brief, then copies exactly what it shows, and says so", async () => {
    const user = userEvent.setup();
    renderDrawer();
    const shown = await screen.findByTestId("coding-agent-brief");
    const prompt = codingAgentPrompt(fixtureBrief(), SETUP_URL);
    expect(shown.textContent).toBe(prompt);
    expect(prompt).toContain("submit_epoch_attempt");
    expect(prompt).toContain("up to 4");
    for (const key of HELD_BACK_KEYS) expect(shown).not.toHaveTextContent(key);

    await user.click(screen.getByRole("button", { name: "Copy brief" }));
    await waitFor(() => expect(clipboard.copy).toHaveBeenCalledTimes(1));
    expect(clipboard.copy.mock.calls[0][0]).toBe(shown.textContent);
    expect(
      await screen.findByText("Copied. Paste it into your coding agent."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument();
    // Copying reads nothing more: what was shown is what went out.
    expect(briefCalls()).toHaveLength(1);
  });

  it("says who pays for checking the attempts, and how many the run has left", async () => {
    renderDrawer();
    await screen.findByTestId("coding-agent-brief");
    expect(
      screen.getByText(
        "Future AGI checks each attempt your coding agent sends as an Epoch on this run, and charges it to this workspace's credits. A run takes at most 4 attempts; this one has 3 left.",
      ),
    ).toBeInTheDocument();
  });

  it("shows a loading skeleton with Preparing brief… and keeps Copy brief off until the brief arrives", () => {
    api.get.mockImplementationOnce(() => new Promise(() => {}));
    renderDrawer();
    expect(
      screen.getByTestId("coding-agent-brief-loading"),
    ).toBeInTheDocument();
    expect(screen.getByText("Preparing brief…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy brief" })).toBeDisabled();
    expect(
      screen.getByText(attemptsLine(undefined), { exact: true }),
    ).toBeInTheDocument();
  });

  it.each(Object.keys(BLOCKED_BRIEFS) as BlockedCode[])(
    "shows why a brief blocked by %s can't be used, in the platform's words, and copies nothing",
    async (code) => {
      api.brief = fixtureBlockedBrief(code);
      const user = userEvent.setup();
      renderDrawer();
      expect(await screen.findByText(BLOCKED_BRIEFS[code])).toBeInTheDocument();
      expect(screen.queryByTestId("coding-agent-brief")).toBeNull();
      expect(document.body).not.toHaveTextContent(code);
      const copy = screen.getByRole("button", { name: "Copy brief" });
      expect(copy).toBeDisabled();
      await user.click(copy).catch(() => {});
      expect(clipboard.copy).not.toHaveBeenCalled();
    },
  );

  it.each([
    [
      "fix_source_running",
      "This run is still going. Run an epoch once it finishes.",
    ],
    ["fix_agent_not_editable", "Epochs can't change this agent yet."],
    ["usage_limit", "AI credits are used up"],
  ])("keeps Copy brief disabled for %s", async (code, message) => {
    api.brief = fixtureBrief({ blocked: { code, message } });
    renderDrawer();
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByTestId("coding-agent-brief")).toBeNull();
    expect(screen.getByRole("button", { name: "Copy brief" })).toBeDisabled();
    expect(clipboard.copy).not.toHaveBeenCalled();
  });

  it("shows the brief, keeps Copy brief enabled, and links the running epoch while fix_run_active", async () => {
    const base = fixtureBrief();
    api.brief = {
      ...base,
      blocked: {
        code: "fix_run_active",
        message:
          "An epoch is already running in this environment. Open it, or wait for it to finish.",
      },
    };
    const user = userEvent.setup();
    renderDrawer();

    const shown = await screen.findByTestId("coding-agent-brief");
    const prompt = codingAgentPrompt(base, SETUP_URL);
    expect(shown.textContent).toBe(prompt);
    const alert = screen.getByTestId("coding-agent-active-epoch-alert");
    expect(alert).toHaveTextContent("An Epoch is running in this environment.");
    expect(alert).toHaveTextContent(
      "Submitting your fix as a candidate becomes available after that Epoch finishes.",
    );
    expect(document.body).not.toHaveTextContent("fix_run_active");

    const openRunning = await screen.findByTestId("open-running-epoch-link");
    expect(openRunning).toHaveTextContent("Open running epoch");
    expect(openRunning).toHaveAttribute(
      "href",
      `/dashboard/simulate/environments/${base.environment.id}/improvements/${RUNNING_FIX_ID}`,
    );

    const copy = screen.getByRole("button", { name: "Copy brief" });
    expect(copy).toBeEnabled();
    await user.click(copy);
    await waitFor(() => expect(clipboard.copy).toHaveBeenCalledTimes(1));
    expect(clipboard.copy.mock.calls[0][0]).toBe(prompt);
    expect(
      await screen.findByText(
        "Copied. Paste it into your coding agent. Submit your candidate after the running Epoch finishes.",
      ),
    ).toBeInTheDocument();
  });

  it("shows the brief and enables Copy brief while issue_epoch_measuring", async () => {
    const base = fixtureBrief();
    api.brief = {
      ...base,
      blocked: {
        code: "issue_epoch_measuring",
        message:
          "An epoch is starting in this environment. Wait for it to start.",
      },
    };
    const user = userEvent.setup();
    renderDrawer();

    const shown = await screen.findByTestId("coding-agent-brief");
    expect(shown.textContent).toBe(codingAgentPrompt(base, SETUP_URL));
    expect(
      screen.getByTestId("coding-agent-active-epoch-alert"),
    ).toHaveTextContent("An Epoch is starting in this environment.");
    expect(screen.queryByTestId("open-running-epoch-link")).toBeNull();
    const copy = screen.getByRole("button", { name: "Copy brief" });
    expect(copy).toBeEnabled();
    await user.click(copy);
    await waitFor(() => expect(clipboard.copy).toHaveBeenCalledTimes(1));
    expect(
      await screen.findByText(
        "Copied. Paste it into your coding agent. Submit your candidate after the starting Epoch finishes.",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "no attempts remain",
      {
        attempts: { used: 4, max: 4 },
        blocked: {
          code: "fix_run_active",
          message:
            "An epoch is already running in this environment. Open it, or wait for it to finish.",
        },
      },
    ],
    [
      "targets are empty",
      {
        targets: [],
        blocked: {
          code: "fix_run_active",
          message:
            "An epoch is already running in this environment. Open it, or wait for it to finish.",
        },
      },
    ],
  ])(
    "keeps Copy brief disabled for fix_run_active when %s",
    async (_label, overrides) => {
      api.brief = fixtureBrief(overrides);
      renderDrawer();
      expect(
        await screen.findByTestId("coding-agent-blocked-alert"),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("coding-agent-brief")).toBeNull();
      expect(screen.getByRole("button", { name: "Copy brief" })).toBeDisabled();
    },
  );

  it("keeps Copy brief disabled when an unblocked brief has empty targets", async () => {
    api.brief = fixtureBrief({ targets: [] });
    renderDrawer();
    await waitFor(() => expect(briefCalls()).toHaveLength(1));
    expect(screen.queryByTestId("coding-agent-brief")).toBeNull();
    expect(screen.getByRole("button", { name: "Copy brief" })).toBeDisabled();
  });

  it("says the run may have been deleted when there is no brief, and copies nothing", async () => {
    api.briefStatus = 404;
    renderDrawer();
    expect(
      await screen.findByText(
        "Future AGI has no brief for this run. The run may have been deleted. Reload the page and try again.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy brief" })).toBeDisabled();
    expect(clipboard.copy).not.toHaveBeenCalled();
  });

  it("refreshes the open brief on epoch and issue state transitions while ignoring repeated heartbeats", async () => {
    const base = fixtureBrief({ attempts: { used: 1, max: 4 } });
    api.brief = base;
    renderDrawer();
    await screen.findByTestId("coding-agent-brief");
    expect(briefCalls()).toHaveLength(1);
    expect(epochSocket.onEvent).not.toBeNull();

    // Unrelated environment events are ignored.
    epochSocket.onEvent?.({
      type: "epoch_update",
      data: {
        environment_id: "00000000-0000-4000-8000-000000000099",
        fix_run_id: "fix-other",
        state: "running",
      },
    });
    epochSocket.onEvent?.({
      type: "issue_epoch_update",
      data: {
        job_id: "issue-other",
        environment_id: "00000000-0000-4000-8000-000000000099",
        workspace_id: null,
        fix_run_id: null,
      },
    });
    await new Promise((r) => setTimeout(r, 25));
    expect(briefCalls()).toHaveLength(1);

    // First sighting of a running epoch in this environment refreshes once.
    api.brief = fixtureBrief({ attempts: { used: 2, max: 4 } });
    epochSocket.onEvent?.({
      type: "epoch_update",
      data: {
        environment_id: base.environment.id,
        fix_run_id: "fix-1",
        state: "running",
      },
    });
    await waitFor(() => expect(briefCalls()).toHaveLength(2));

    // Repeated heartbeat with the same (fix_run_id, state) does not spam refetches.
    epochSocket.onEvent?.({
      type: "epoch_update",
      data: {
        environment_id: base.environment.id,
        fix_run_id: "fix-1",
        state: "running",
      },
    });
    await new Promise((r) => setTimeout(r, 25));
    expect(briefCalls()).toHaveLength(2);

    // Transition to a terminal state refreshes so attempts left and blocker update.
    api.brief = fixtureBrief({ attempts: { used: 3, max: 4 } });
    epochSocket.onEvent?.({
      type: "epoch_update",
      data: {
        environment_id: base.environment.id,
        fix_run_id: "fix-1",
        state: "completed",
      },
    });
    await waitFor(() => expect(briefCalls()).toHaveLength(3));
    expect(
      await screen.findByText(/this one has 1 left\./),
    ).toBeInTheDocument();

    // issue_epoch_update for this environment refreshes (e.g. measuring ended).
    epochSocket.onEvent?.({
      type: "issue_epoch_update",
      data: {
        job_id: "issue-job-1",
        environment_id: base.environment.id,
        workspace_id: null,
        fix_run_id: null,
      },
    });
    await waitFor(() => expect(briefCalls()).toHaveLength(4));

    // Socket reconnect invalidates to recover missed transitions.
    epochSocket.onEvent?.({ type: "reconnected" });
    await waitFor(() => expect(briefCalls()).toHaveLength(5));
  });

  it("keeps the brief mounted while the drawer is closing instead of going blank immediately", async () => {
    const { setOpen } = renderDrawer(true);
    await screen.findByTestId("coding-agent-brief");

    setOpen(false);
    // Content must remain mounted while the drawer slides out (until onExited).
    expect(screen.getByTestId("coding-agent-brief")).toBeInTheDocument();
  });

  it("shows a loading state while Retry is reading the brief after a failed refresh", async () => {
    const user = userEvent.setup();
    const { setOpen } = renderDrawer(true);
    await screen.findByTestId("coding-agent-brief");

    // Reopen into a failed refresh so cached data remains while error is active
    // (react-query v5 keeps isPending/isLoading false during Retry refetch).
    setOpen(false);
    api.briefStatus = 404;
    setOpen(true);

    expect(
      await screen.findByText("Couldn't read the brief"),
    ).toBeInTheDocument();

    let resolveRetry!: (val: { data: unknown }) => void;
    api.get.mockImplementationOnce(
      () => new Promise((resolve) => { resolveRetry = resolve; }),
    );
    await user.click(screen.getByRole("button", { name: "Retry" }));

    expect(
      await screen.findByTestId("coding-agent-brief-loading"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Couldn't read the brief")).toBeNull();

    resolveRetry({ data: fixtureBrief() });
    expect(
      await screen.findByTestId("coding-agent-brief"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Copy brief" })).toBeEnabled(),
    );
  });
});
