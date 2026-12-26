import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SnackbarProvider } from "notistack";

import { render } from "src/utils/test-utils";
import { fixtureBrief } from "src/api/simulate-environments/__tests__/fixtures/codingAgent";
import { FIX_RUN_FIXTURES } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";
import type { AgentFixCandidateApi } from "src/generated/api-contracts/api.schemas";

const navigate = vi.hoisted(() => vi.fn());
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useNavigate: () => navigate,
}));

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return { ...actual, default: { get: api.get, post: api.post } };
});

const clipboard = vi.hoisted(() => ({
  copy: vi.fn(async (_text: unknown) => true),
}));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: clipboard.copy,
}));

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useCapabilities: () => ({
    data: { coding_agent_attempts_enabled: true },
    isLoading: false,
    isError: false,
  }),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
}));

const { default: VerifyChangeDrawer } = await import("../VerifyChangeDrawer");
const { default: CandidatesTable } = await import("../CandidatesTable");
const { default: FixCostTab } = await import("../FixCostTab");
const { default: ShipCandidateDrawer } = await import("../ShipCandidateDrawer");
const { checkRunsForScenarios } = await import(
  "src/api/simulate-environments/fixRuns"
);
const { displayState, fixName, heldToRows, isReadyToShip, winnerOf } =
  await import("../fixRunView");

const ENV_ID = "11111111-1111-4111-8111-111111111111";
const RUN_ID = "22222222-2222-4222-8222-222222222222";
const V1_ID = "33333333-3333-4333-8333-333333333333";
const V4_ID = "44444444-4444-4444-8444-444444444444";
const NEW_VERIFY_ID = "55555555-5555-4555-8555-555555555555";

const baseOptions = (overrides = {}) => ({
  environment: { id: ENV_ID, name: "Customer Support Line", version: 3 },
  agent_versions: [
    {
      id: V4_ID,
      version_number: 4,
      label: "v4",
      ref: "main @ b2ca42d",
      is_default: true,
      created_at: "2026-12-03T09:00:00Z",
    },
    {
      id: V1_ID,
      version_number: 1,
      label: "v1",
      ref: null,
      is_default: false,
      created_at: "2026-12-01T09:00:00Z",
    },
  ],
  baseline_runs: [
    {
      id: RUN_ID,
      number: 2,
      agent_version_id: V1_ID,
      agent_version_label: "v1",
      finished_at: "2026-12-02T09:00:00Z",
      scenario_count: 52,
      failed_count: 14,
    },
  ],
  selected_run_id: RUN_ID,
  counts: { total: 52, held_back: 20, must_pass: 34 },
  attempts: { used: 1, max: 4 },
  blocked: null,
  ...overrides,
});

function renderWithQuery(ui: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <SnackbarProvider>{ui}</SnackbarProvider>
    </QueryClientProvider>,
  );
}

describe("VerifyChangeDrawer & Flow D result surfaces", () => {
  beforeEach(() => {
    navigate.mockReset();
    api.get.mockReset();
    api.post.mockReset();
    clipboard.copy.mockClear();
  });

  it("loads verify-options, shows scenario split + Charged like a run, and submits verify-change", async () => {
    const user = userEvent.setup();
    api.get.mockResolvedValue({ data: baseOptions() });
    api.post.mockResolvedValue({
      data: { id: NEW_VERIFY_ID, environment_id: ENV_ID },
    });
    const onClose = vi.fn();

    renderWithQuery(
      <VerifyChangeDrawer open onClose={onClose} envId={ENV_ID} />,
    );

    expect(
      await screen.findByText("52 scenarios · 20 held back · 34 must-pass"),
    ).toBeInTheDocument();
    expect(screen.getByText("Charged like a run")).toBeInTheDocument();
    expect(
      screen.getByText("1 of 4 candidates used on this baseline"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("verify-copy-brief")).toBeInTheDocument();

    await user.click(screen.getByTestId("verify-submit"));

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(
        "/simulate/api/agent-fix-runs/verify-change/",
        { source_run_id: RUN_ID, agent_version_id: V4_ID, notify_me: true },
      ),
    );
    expect(onClose).toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      `/dashboard/simulate/environments/${ENV_ID}/improvements/${NEW_VERIFY_ID}`,
      undefined,
    );
  });

  it("doesn't move someone who left the page before the verification started", async () => {
    const user = userEvent.setup();
    api.get.mockResolvedValue({ data: baseOptions() });
    let answer: (value: unknown) => void = () => {};
    api.post.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const onClose = vi.fn();
    const { unmount } = renderWithQuery(
      <VerifyChangeDrawer open onClose={onClose} envId={ENV_ID} />,
    );
    await screen.findByText("52 scenarios · 20 held back · 34 must-pass");
    await user.click(screen.getByTestId("verify-submit"));
    await waitFor(() => expect(api.post).toHaveBeenCalled());

    unmount();
    answer({ data: { id: NEW_VERIFY_ID, environment_id: ENV_ID } });
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });

    expect(navigate).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("still opens the verification when a choice changes while it starts", async () => {
    const user = userEvent.setup();
    api.get.mockResolvedValue({ data: baseOptions() });
    let answer: (value: unknown) => void = () => {};
    api.post.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const onClose = vi.fn();
    renderWithQuery(
      <VerifyChangeDrawer open onClose={onClose} envId={ENV_ID} />,
    );
    await screen.findByText("52 scenarios · 20 held back · 34 must-pass");
    await user.click(screen.getByTestId("verify-submit"));
    await waitFor(() => expect(api.post).toHaveBeenCalled());

    await user.click(screen.getAllByRole("combobox")[0]);
    const options = await screen.findAllByRole("option");
    await user.click(options[options.length - 1]);
    answer({ data: { id: NEW_VERIFY_ID, environment_id: ENV_ID } });

    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(navigate).toHaveBeenCalledWith(
      `/dashboard/simulate/environments/${ENV_ID}/improvements/${NEW_VERIFY_ID}`,
      undefined,
    );
  });

  it("disables Verify and shows warning when backend reports a blocker", async () => {
    api.get.mockResolvedValue({
      data: baseOptions({
        blocked: {
          code: "fix_verify_needs_version",
          message:
            "Create or sync another agent version before verifying a change.",
        },
      }),
    });

    renderWithQuery(
      <VerifyChangeDrawer open onClose={vi.fn()} envId={ENV_ID} />,
    );

    expect(await screen.findByTestId("verify-blocked")).toHaveTextContent(
      "Create or sync another agent version before verifying a change.",
    );
    expect(screen.getByTestId("verify-submit")).toBeDisabled();
  });

  it("keeps Copy brief working when an epoch is running in the environment", async () => {
    const user = userEvent.setup();
    const activeBrief = fixtureBrief({
      blocked: {
        code: "fix_run_active",
        message:
          "An epoch is already running in this environment. Open it, or wait for it to finish.",
      },
    });
    api.get.mockImplementation((url: string) => {
      if (url.includes("coding-agent-brief")) {
        return Promise.resolve({ data: activeBrief });
      }
      return Promise.resolve({
        data: baseOptions({
          blocked: {
            code: "fix_run_active",
            message:
              "An epoch is already running in this environment. Open it, or wait for it to finish.",
          },
        }),
      });
    });

    renderWithQuery(
      <VerifyChangeDrawer open onClose={vi.fn()} envId={ENV_ID} />,
    );

    expect(await screen.findByTestId("verify-blocked")).toBeInTheDocument();
    expect(screen.getByTestId("verify-submit")).toBeDisabled();

    await user.click(screen.getByTestId("verify-copy-brief"));
    await waitFor(() => expect(clipboard.copy).toHaveBeenCalledTimes(1));
    expect(clipboard.copy.mock.calls[0][0]).toContain(activeBrief.instructions);
    expect(screen.getByTestId("verify-copy-brief")).toHaveTextContent("Copied");
  });

  it("formats verify title, candidate cost (X6), and hides patch download on Ship drawer", () => {
    const base = structuredClone(
      FIX_RUN_FIXTURES.find((f) => f.id === "fix-ready-github")!,
    );
    const verifyFix = {
      ...base,
      mode: "verify" as const,
      baseline_run: {
        id: RUN_ID,
        run_id: null,
        number: 2,
        agent_version_id: V1_ID,
        agent_version_label: "v1",
        agent_version_number: 1,
      },
      checked_version: {
        id: V4_ID,
        version_number: 4,
        label: "v4",
        ref: "main @ b2ca42d",
      },
      request: {
        ...base.request,
        surfaces: [],
        verify_change: {
          candidate_agent_version_id: V4_ID,
          candidate_version_number: 4,
          summary: "",
          number: 1,
        },
      },
      candidates: base.candidates.map((c: AgentFixCandidateApi) => ({
        ...c,
        cost_credits: c.outcome === "winner" ? 125 : 90,
      })),
    };

    expect(fixName(verifyFix)).toBe("Verify v4 against Run 2");
    expect(
      heldToRows(verifyFix).find(
        (r: { label: string }) => r.label === "Billing",
      )?.value,
    ).toBe("Charged like a run");

    renderWithQuery(
      <>
        <CandidatesTable fix={verifyFix} />
        <FixCostTab fix={verifyFix} />
        <ShipCandidateDrawer
          fix={verifyFix}
          winner={verifyFix.candidates[0]}
          open
          onClose={vi.fn()}
          onConfirm={vi.fn()}
        />
      </>,
    );

    expect(screen.getAllByTestId("candidate-cost")[0]).toHaveTextContent(
      "125 credits",
    );
    expect(screen.getByTestId("cost-by-candidate")).toHaveTextContent(
      "125 credits",
    );
    expect(screen.getByTestId("cost-Billing")).toHaveTextContent(
      "Charged like a run",
    );
    expect(screen.queryByTestId("ship-yourself-section")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Make default" }),
    ).toBeInTheDocument();
  });

  it("populates verify baseline check run for Scenarios diff and preserves earlier chain winners", () => {
    const base = structuredClone(
      FIX_RUN_FIXTURES.find((f) => f.id === "fix-ready-github")!,
    );
    const verifyChainWithEarlierWinner = {
      ...base,
      mode: "verify",
      state: "no_improvement",
      check_runs: [],
      source_run_id: RUN_ID,
      baseline_run: {
        id: RUN_ID,
        run_id: "77777777-7777-4777-8777-777777777777",
        number: 2,
        agent_version_id: V1_ID,
        agent_version_label: "v1",
        agent_version_number: 1,
      },
      request: {
        ...base.request,
        verify_change: {
          candidate_agent_version_id: V4_ID,
          candidate_version_number: 4,
          summary: "",
          number: 2,
        },
      },
      candidates: [
        { ...base.candidates[0], id: "cand-1", attempt: 1, outcome: "winner" },
        {
          ...base.candidates[1],
          id: "cand-2",
          attempt: 2,
          outcome: "rejected",
        },
      ],
    };

    const { before, after } = checkRunsForScenarios(
      verifyChainWithEarlierWinner,
      "cand-1",
    );
    expect(before).toEqual([
      {
        id: RUN_ID,
        label: "baseline",
        state: "completed",
        run_id: "77777777-7777-4777-8777-777777777777",
        test_execution_id: RUN_ID,
      },
    ]);
    expect(after).toEqual(
      verifyChainWithEarlierWinner.candidates[0].check_runs,
    );
    expect(winnerOf(verifyChainWithEarlierWinner)?.id).toBe("cand-1");
    expect(isReadyToShip(verifyChainWithEarlierWinner)).toBe(true);
    expect(displayState(verifyChainWithEarlierWinner)).toBe("ready");
  });
});
