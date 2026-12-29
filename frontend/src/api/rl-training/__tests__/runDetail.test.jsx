import { beforeEach, describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// The real endpoint registry, so a path without a manifest entry fails here.
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

const { default: axios } = await import("src/utils/axios");
const {
  attemptFromApi,
  attemptsFromApi,
  useAttempt,
  useAttemptLog,
  useRunAttempts,
} = await import("../runDetail");

// One client a test, so a rerender keeps its cache.
let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  axios.get.mockReset().mockResolvedValue({ data: { count: 0, results: [] } });
});

describe("run detail reads", () => {
  it("reads a run's attempts from the top-level list, filtered by run and result", async () => {
    renderHook(() => useRunAttempts("env-1", "tr_1", { result: "failed" }), {
      wrapper,
    });
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(
        "/simulate/api/rl-ui/env-1/attempts/",
        {
          params: { run: "tr_1", page: 1, page_size: 50, result: "failed" },
          signal: expect.any(AbortSignal),
        },
      ),
    );
  });

  it("keeps a run's page on screen while the next loads, never another run's", async () => {
    const { result, rerender } = renderHook(
      ({ run, page }) => useRunAttempts("env-1", run, { page }),
      { wrapper, initialProps: { run: "tr_1", page: 1 } },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    axios.get.mockReturnValue(new Promise(() => {}));
    rerender({ run: "tr_1", page: 2 });
    expect(result.current.isPlaceholderData).toBe(true);
    rerender({ run: "tr_2", page: 2 });
    expect(result.current.data).toBeUndefined();
  });

  it('reads an attempt\'s unpriced credits, null or "0", as not priced', () => {
    const { results } = attemptsFromApi({
      results: [{ credits: "0" }, { credits: null }, { credits: "0.1200" }],
    });
    expect(results.map((row) => row.credits)).toEqual([null, null, 0.12]);
  });

  it("reads a log that wasn't kept as no log, not an error", async () => {
    // The axios interceptor's shape: the body plus statusCode.
    axios.get.mockRejectedValue({
      error: "log_not_kept",
      message: "No log kept for this attempt.",
      statusCode: 404,
    });
    const { result } = renderHook(() => useAttemptLog("env-1", "s_1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toBeNull();
  });

  it("reads a replay sent before #9036: customer JSON, string output, no has_log", () => {
    const attempt = attemptFromApi({
      attempt_ref: "s_1",
      kind: "outside_agent",
      result: "not_scored",
      not_scored_reason: "grading_error",
      rules: [{ rule: "r1", what: "", kind: "code", held: null }],
      replay: [
        {
          role: "customer",
          text: '{"result": null, "customer": "Thanks!", "conversation_ended": false}',
        },
        { role: "customer", text: '{"note": "x"}' },
        {
          role: "tool",
          tool: "find",
          arguments: {},
          ok: false,
          output: "oops",
        },
      ],
    });
    expect(attempt.replay).toEqual([
      { role: "customer", text: "Thanks!" },
      { role: "customer", text: '{"note": "x"}' },
      { role: "tool", tool: "find", arguments: {}, ok: false, output: "oops" },
    ]);
    expect(attempt.rules).toEqual([{ ruleId: "r1", name: "r1", held: null }]);
    expect(attempt.hasLog).toBeNull();
  });

  it("routes ready attempts and detail to rl-ui/ready/", async () => {
    const sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
    const u = (p) => `/simulate/api/rl-ui/ready/${sid}/${p}`;
    renderHook(() => useRunAttempts(`ready:${sid}`, "tr_r1"), { wrapper });
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(u("attempts/"), {
        params: { run: "tr_r1", page: 1, page_size: 50 },
        signal: expect.any(AbortSignal),
      }),
    );
    renderHook(() => useAttempt(`ready:${sid}`, "s_1"), { wrapper });
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(u("attempts/s_1/"), {
        signal: expect.any(AbortSignal),
      }),
    );
  });
});
