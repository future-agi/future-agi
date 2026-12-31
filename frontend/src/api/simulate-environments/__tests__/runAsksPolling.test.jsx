import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as epoch from "src/hooks/useEpochSocket";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});

const { default: axios } = await import("src/utils/axios");
const { RUNNING_POLL_MS, useRunAsk, useRunAsks } = await import("../runAsks");

const RUN = "0d4c7a9e-1b2f-4c3d-8e5f-6a7b8c9d0e1f";
const ASK = "2f6e9c1a-3d4b-4e5f-8a71-8c9d0e1f2a3b";
const CALLS = [
  "1e5d8b0f-2c3a-4d4e-9f60-7b8c9d0e1f20",
  "1e5d8b0f-2c3a-4d4e-9f60-7b8c9d0e1f21",
];

// One typed question over two calls, `answered` of them graded, as the run page
// reads it (simulate/selectors/run_asks.py ask_summary and ask_rows, through
// AskSummarySerializer and AskDetailResponseSerializer).
const summary = (status, answered, { stop_cause = "" } = {}) => ({
  id: ASK,
  status,
  stop_cause,
  created_at: "2026-12-20T10:00:00Z",
  asked_by: "Asha",
  selection_kind: "runs",
  note: "",
  requested: CALLS.length,
  pending: CALLS.length - answered,
  credits_estimate: 0.22,
  questions: [
    {
      key: "q1",
      name: "Did the agent apologise?",
      answer_type: "yes_no",
      labels: ["Yes", "No"],
      kinds: ["transcript"],
      configured_eval: null,
      counts: {
        requested: CALLS.length,
        answered,
        unmeasured: 0,
        not_applicable: 0,
        grading_error: 0,
        infrastructure_error: 0,
        cancelled: 0,
        pending: CALLS.length - answered,
        calls_gone: 0,
        rate: { answered, labels: { Yes: answered, No: 0 } },
      },
    },
  ],
});
const detail = (status, answered, extra) => ({
  ...summary(status, answered, extra),
  results: CALLS.map((call, index) => ({
    call_execution_id: call,
    test_execution_id: RUN,
    call_name: `Refund, trial ${index + 1}`,
    question_key: "q1",
    state: index < answered ? "answered" : "pending",
    cause: "",
    answer: index < answered ? "Yes" : null,
    score: index < answered ? 1 : null,
    confidence: null,
    reason: index < answered ? "It said sorry." : null,
    finished_at: index < answered ? "2026-12-20T10:01:00Z" : null,
  })),
});
const page = (...results) => ({
  count: results.length,
  next: null,
  previous: null,
  total_pages: 1,
  current_page: 1,
  results,
});

const serve = (...answers) => {
  answers.slice(0, -1).forEach((data) => {
    axios.get.mockResolvedValueOnce({ data });
  });
  axios.get.mockResolvedValue({ data: answers.at(-1) });
};
const wait = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

// The server sends an update when an ask starts, finishes or is stopped, and
// none when an answer is stored, so none arrives in these tests.
describe("a run's asks while the live socket is connected", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    axios.get.mockReset();
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("shows each answer of a running ask as it lands, then stops reading", async () => {
    serve(detail("running", 0), detail("running", 1), detail("finished", 2));
    const { result, unmount } = renderHook(() => useRunAsk(RUN, ASK), {
      wrapper,
    });
    await wait(100);
    expect(result.current.data.pending).toBe(2);

    await wait(RUNNING_POLL_MS);
    expect(result.current.data.questions[0].counts.answered).toBe(1);

    await wait(RUNNING_POLL_MS);
    expect(result.current.data.status).toBe("finished");
    await wait(RUNNING_POLL_MS * 6);
    expect(axios.get).toHaveBeenCalledTimes(3);
    unmount();
  });

  it("shows the answers that land after a stop", async () => {
    const stopped = { stop_cause: "person" };
    serve(detail("stopped", 1, stopped), detail("stopped", 2, stopped));
    const { result, unmount } = renderHook(() => useRunAsk(RUN, ASK), {
      wrapper,
    });
    await wait(100);
    expect(result.current.data.results[1].state).toBe("pending");

    await wait(RUNNING_POLL_MS);
    expect(result.current.data.results[1].state).toBe("answered");
    unmount();
  });

  it("keeps the list in step until every shown ask is settled", async () => {
    serve(page(summary("running", 1)), page(summary("finished", 2)));
    const { result, unmount } = renderHook(() => useRunAsks(RUN), { wrapper });
    await wait(100);
    expect(result.current.data.pages[0].results[0].status).toBe("running");

    await wait(RUNNING_POLL_MS);
    expect(result.current.data.pages[0].results[0].status).toBe("finished");
    await wait(RUNNING_POLL_MS * 6);
    expect(axios.get).toHaveBeenCalledTimes(2);
    unmount();
  });
});
