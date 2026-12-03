import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// The drawer runs against the real `useDebugAnalysis`; only the transport and
// the neighbours it does not own are stubbed.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});
vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunCalls: () => ({ tasks: [], groups: [], isLoading: false }),
}));
const useFeatureAllowed = vi.fn();
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: (...args: unknown[]) => useFeatureAllowed(...args),
}));

// The mocked transport: only `get` and `post` exist on it.
const { default: transport } = await import("src/utils/axios");
const axios = transport as unknown as { get: Mock; post: Mock };
const { default: FixMyAgentDrawer } = await import("../FixMyAgentDrawer");

const TOO_FEW = "You need at least 15 connected calls to debug failures.";

const renderDrawer = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const tree = (open: boolean) => (
    <QueryClientProvider client={client}>
      <FixMyAgentDrawer
        open={open}
        onClose={() => {}}
        executionId="ex1"
        stats={{ failed: 1 }}
        blockedReason={null}
        onLaunch={() => {}}
        onViewCalls={() => {}}
      />
    </QueryClientProvider>
  );
  const view = render(tree(true));
  return { ...view, setOpen: (open: boolean) => view.rerender(tree(open)) };
};

beforeEach(() => {
  axios.get.mockReset();
  axios.post.mockReset();
  useFeatureAllowed.mockReturnValue({
    allowed: false,
    isLoading: false,
    isError: false,
  });
});

describe("FixMyAgentDrawer request errors", () => {
  it("says so when a retry of a failed diagnosis fails too", async () => {
    axios.get.mockResolvedValue({
      data: { status: "failed", error_message: "Debug analysis failed" },
    });
    axios.post.mockRejectedValue({
      statusCode: 500,
      message: "Internal Server Error",
    });
    const user = userEvent.setup();
    renderDrawer();

    expect(await screen.findByText(/Debug analysis failed/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Try again" }));

    // The old failure is gone: the retry's own failure is what the page says.
    expect(
      await screen.findByText("Couldn't read this run. Try again."),
    ).toBeVisible();
    expect(screen.queryByText(/Debug analysis failed/)).toBeNull();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(axios.post).toHaveBeenCalledTimes(1);
  });

  it.each([
    [
      "execution_not_completed",
      "Diagnosis is available once every call in this run finishes.",
      true,
    ],
    [
      "execution_calls_unfinished",
      "Some calls in this run didn’t finish, so Debug failures can’t read it.",
      true,
    ],
    ["investigation_too_few_calls", TOO_FEW, false],
    [
      "investigation_nothing_failed",
      "Nothing failed in this run, so there’s nothing to debug.",
      false,
    ],
  ])(
    "says why a %s refusal stopped the diagnosis",
    async (code, words, canAskAgain) => {
      axios.get.mockResolvedValue({ data: { status: "not_requested" } });
      axios.post.mockRejectedValue({ statusCode: 409, code, detail: "raw" });
      renderDrawer();

      expect(await screen.findByText(words)).toBeVisible();
      expect(screen.queryByText("raw")).toBeNull();
      // A run whose calls may still finish can be asked again; the counts' answer stands.
      expect(!!screen.queryByRole("button", { name: "Try again" })).toBe(
        canAskAgain,
      );
    },
  );

  it("starts fresh on a reopen: no old refusal, and the request is sent again", async () => {
    axios.get.mockResolvedValue({ data: { status: "not_requested" } });
    axios.post.mockRejectedValueOnce({ code: "investigation_too_few_calls" });
    axios.post.mockResolvedValue({ data: { status: "running" } });
    const { setOpen } = renderDrawer();

    expect(await screen.findByText(TOO_FEW)).toBeVisible();
    expect(axios.post).toHaveBeenCalledTimes(1);

    // The run has since become eligible; the drawer stays mounted throughout.
    setOpen(false);
    setOpen(true);

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText(TOO_FEW)).toBeNull());
  });

  it("surfaces the tool-call scoring warning above Run Epoch", async () => {
    useFeatureAllowed.mockReturnValue({
      allowed: true,
      isLoading: false,
      isError: false,
    });
    axios.get.mockResolvedValue({
      data: {
        status: "completed",
        summary: {
          measured_call_count: 10,
          broken_goal_count: 1,
          broken_call_count: 2,
          one_off_count: 0,
        },
        goals: [
          {
            goal: "issue_refund",
            label: "Issues refund",
            criteria: "Pass when: refund is issued.",
            broken_call_ids: ["c3", "c4"],
            tested_call_count: 10,
            ways: [
              {
                id: "w1",
                title: "Skipped refund",
                phrase: "skips issuing the refund",
                call_ids: ["c3", "c4"],
              },
            ],
            unexplained_call_ids: [],
          },
        ],
        one_offs: [],
        scoring_warning: {
          kind: "tool_evaluation_disabled",
          affected_call_ids: ["c1", "c2"],
          affected_call_count: 2,
          affected_goals: ["issue_refund"],
          message:
            "2 calls passed their checks, but may not have done the work. Tool-call checks are off — turning them on and re-grading may catch failures transcript checks missed.",
          estimated_regrade_credits: 12,
          regrade_call_count: 10,
        },
      },
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <FixMyAgentDrawer
          open
          onClose={() => {}}
          envId="env-1"
          executionId="ex1"
          stats={{ failed: 2 }}
          blockedReason={null}
          canRegrade
          onLaunch={() => {}}
          onViewCalls={() => {}}
        />
      </QueryClientProvider>,
    );

    const warningEl = await screen.findByTestId("tool-check-scoring-warning");
    expect(warningEl).toBeVisible();
    const epochBtn = screen.getByRole("button", { name: /run epoch/i });
    expect(
      Boolean(
        warningEl.compareDocumentPosition(epochBtn) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
  });
});
