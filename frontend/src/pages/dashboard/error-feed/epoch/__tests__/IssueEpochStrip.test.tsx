import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";

import {
  SOURCE_RUN_ID,
  fixtureBrief,
  outsideAttemptFix,
} from "src/api/simulate-environments/__tests__/fixtures/codingAgent";
import { fixtureFixRun } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";
import type { AgentFixRunDetailApi } from "src/generated/api-contracts/api.schemas";

// The issue job's summary of its epoch (`summary`, no run named) or the epoch's own read.
type IssueEpoch = Partial<AgentFixRunDetailApi> & { summary?: boolean };

const caps = vi.hoisted(() => ({ codingAgent: true }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("src/hooks/useCapabilities")>();
  return {
    ...actual,
    useCapabilities: () => ({
      data: { coding_agent_attempts_enabled: caps.codingAgent },
      isLoading: false,
      isError: false,
    }),
    useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
  };
});

// The issue's epoch: the job's summary of it (no run named) or the epoch's own read.
const issue = vi.hoisted(() => ({
  epoch: null as IssueEpoch | null,
  phase: "launched" as string,
  ending: null as string | null,
  stopMutate: vi.fn(),
}));
vi.mock("src/api/errorFeed/epochFromIssue", () => ({
  useIssueEpoch: () => ({
    status: {
      jobId: "job-1",
      phase: issue.phase,
      ending: issue.ending,
      epoch: issue.epoch,
    },
    known: true,
  }),
  useStopIssueEpoch: () => ({ mutate: issue.stopMutate, isPending: false }),
}));

const api = vi.hoisted(() => ({
  get: vi.fn<(url: string, config?: unknown) => Promise<{ data: unknown }>>(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  api.get.mockImplementation((url) =>
    url === actual.endpoints.agentFixRuns.codingAgentBrief()
      ? Promise.resolve({ data: fixtureBrief() })
      : Promise.reject(new Error(`unexpected GET ${url}`)),
  );
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const clipboard = vi.hoisted(() => ({
  copy: vi.fn(async (_text: unknown) => true),
}));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: clipboard.copy,
}));

const { default: IssueEpochStrip } = await import("../IssueEpochStrip");

const fullRead = () =>
  outsideAttemptFix(structuredClone(fixtureFixRun("fix-ready-archive")));

function renderStrip() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <SnackbarProvider>
        <MemoryRouter>
          <IssueEpochStrip
            clusterId="cl-1"
            projectId="p-1"
            onRunAgain={vi.fn()}
          />
        </MemoryRouter>
      </SnackbarProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  caps.codingAgent = true;
  issue.epoch = fullRead();
  issue.phase = "launched";
  issue.ending = null;
  issue.stopMutate.mockClear();
  api.get.mockClear();
  clipboard.copy.mockClear();
});

describe("Issue epoch strip never upsells coding agent on paid Epochs (A14)", () => {
  it("is not there while the setting is off", () => {
    caps.codingAgent = false;
    renderStrip();
    expect(screen.getByTestId("issue-epoch-strip")).toBeInTheDocument();
    expect(
      screen.queryByTestId("issue-copy-for-coding-agent"),
    ).not.toBeInTheDocument();
  });

  it("never renders Copy for coding agent on the issue strip even when capability is on and source_run_id is present", () => {
    caps.codingAgent = true;
    renderStrip();
    expect(screen.getByTestId("issue-epoch-strip")).toBeInTheDocument();
    expect(
      screen.queryByTestId("issue-copy-for-coding-agent"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Copy for coding agent/i),
    ).not.toBeInTheDocument();
    expect(api.get).not.toHaveBeenCalled();
  });

  it("also hides Copy for coding agent on a failed engine Epoch", () => {
    issue.epoch = {
      ...structuredClone(fixtureFixRun("fix-failed")),
      source_run_id: SOURCE_RUN_ID,
    };
    renderStrip();
    expect(screen.getByTestId("issue-epoch-strip")).toBeInTheDocument();
    expect(
      screen.queryByTestId("issue-copy-for-coding-agent"),
    ).not.toBeInTheDocument();
  });

  it("shows queue position in the issue strip badge when queued", () => {
    issue.epoch = {
      ...structuredClone(fixtureFixRun("fix-queued")),
      queue: {
        position: 2,
        ahead: 1,
        reason: "platform_capacity",
        estimated_wait_seconds: 120,
      },
    };
    renderStrip();
    const strip = screen.getByTestId("issue-epoch-strip");
    expect(strip).toHaveTextContent("Queued (#2 in line)");
    expect(strip).toHaveTextContent("is queued for platform capacity.");
  });
});

describe("IssueEpochStrip Viewer locks", () => {
  it("disables Stop with viewer.stop copy when measuring and sends no stop request", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
      canUnlockVersion: false,
    });
    issue.epoch = null;
    issue.phase = "measuring";
    try {
      renderStrip();
      const stopBtn = screen.getByRole("button", { name: "Stop" });
      expect(stopBtn).toBeDisabled();
      await userEvent.setup().hover(stopBtn.parentElement!);
      expect(
        await screen.findByText("You don't have permission to stop runs."),
      ).toBeInTheDocument();
      expect(issue.stopMutate).not.toHaveBeenCalled();
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue({
        canCreate: true,
        canEdit: true,
        canRun: true,
        canUnlockVersion: true,
      });
    }
  });

  it("disables Run Epoch again for a Viewer on a failed retryable epoch", () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
      canUnlockVersion: false,
    });
    issue.epoch = structuredClone(fixtureFixRun("fix-failed"));
    issue.phase = "launched";
    try {
      renderStrip();
      const againBtn = screen.getByRole("button", { name: /again/i });
      expect(againBtn).toBeDisabled();
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue({
        canCreate: true,
        canEdit: true,
        canRun: true,
        canUnlockVersion: true,
      });
    }
  });
});
