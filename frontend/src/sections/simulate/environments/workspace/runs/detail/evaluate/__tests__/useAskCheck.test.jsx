import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";

const checkAsk = vi.fn();
const launchAsk = vi.fn();
vi.mock("src/api/simulate-environments/runAsks", async (orig) => ({
  ...(await orig()),
  checkAsk: (...args) => checkAsk(...args),
  launchAsk: (...args) => launchAsk(...args),
}));

const { default: useAskCheck } = await import("../useAskCheck");
const { noteListed, requestOfBody, settleListed } = await import(
  "../askLaunch"
);

const CHECK = {
  requested: 2,
  answers: 2,
  credits_estimate: null,
  priced_by_use: ["Task success v2"],
  refusal: null,
  questions: [{ name: "Task success v2", ready: 2, by_kind: {} }],
};
const BODY = { selection: { kind: "runs" }, questions: [{ q: 1 }] };
const OTHER = { selection: { kind: "runs" }, questions: [{ q: 2 }] };
const STALE = new Set(["cost_changed"]);

// Checks wait out a 500 ms debounce: give each wait room past it.
const SLOW = { timeout: 3000 };

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};

const renderCheck = (props = {}) => {
  const onLaunched = vi.fn();
  const onMaybeLaunched = vi.fn();
  const base = {
    executionId: "hook-run",
    body: BODY,
    canCheck: true,
    stale: STALE,
    checkFailed: "Couldn't check these trials",
    launchFailed: "Couldn't start the ask",
    onLaunched,
    onMaybeLaunched,
    ...props,
  };
  const utils = renderHook((over) => useAskCheck({ ...base, ...over }), {
    initialProps: {},
  });
  return { ...utils, onLaunched, onMaybeLaunched };
};

const keyOf = (n) => launchAsk.mock.calls[n][2].launchKey;

beforeEach(() => {
  checkAsk.mockReset();
  launchAsk.mockReset();
  checkAsk.mockResolvedValue(CHECK);
  launchAsk.mockResolvedValue({ id: "ask-new", status: "running" });
});

describe("useAskCheck", () => {
  it("launches exactly the check it showed, with the body it checked", async () => {
    const { result, onLaunched } = renderCheck({ executionId: "hook-run-1" });
    await waitFor(() => expect(result.current.canLaunch).toBe(true), SLOW);

    await act(() => result.current.launch());

    expect(checkAsk).toHaveBeenCalledWith("hook-run-1", BODY);
    expect(launchAsk).toHaveBeenCalledWith(
      "hook-run-1",
      BODY,
      expect.objectContaining({ ...CHECK, launchKey: expect.any(String) }),
    );
    expect(onLaunched).toHaveBeenCalledWith("ask-new");
  });

  it("sends one launch when Evaluate is pressed twice before it answers", async () => {
    const pending = deferred();
    launchAsk.mockReturnValue(pending.promise);
    const { result, onLaunched } = renderCheck({ executionId: "hook-run-2" });
    await waitFor(() => expect(result.current.canLaunch).toBe(true), SLOW);

    await act(async () => {
      result.current.launch();
      result.current.launch();
    });
    await act(async () => pending.resolve({ id: "ask-new" }));

    expect(launchAsk).toHaveBeenCalledTimes(1);
    expect(onLaunched).toHaveBeenCalledTimes(1);
  });

  it("shows only the latest check when an earlier one answers late", async () => {
    const late = deferred();
    checkAsk
      .mockReturnValueOnce(late.promise)
      .mockResolvedValueOnce({ ...CHECK, requested: 7 });
    const { result, rerender } = renderCheck({ executionId: "hook-run-3" });
    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(1), SLOW);

    rerender({ body: OTHER });
    await waitFor(() => expect(result.current.check?.requested).toBe(7), SLOW);
    await act(async () => late.resolve({ ...CHECK, requested: 1 }));

    expect(result.current.check.requested).toBe(7);
  });

  it("keeps the launch key after a launch that got no answer, even in a new composer, until one is answered", async () => {
    launchAsk.mockRejectedValueOnce({ message: "Network Error" });
    const first = renderCheck({ executionId: "hook-run-4" });
    await waitFor(
      () => expect(first.result.current.canLaunch).toBe(true),
      SLOW,
    );
    await act(() => first.result.current.launch());

    // It may have started: said so, and the results are read again.
    expect(first.result.current.notice).toMatch(/may have started/);
    // An edit clears the notice, but not the doubt.
    expect(first.result.current.unanswered).toBe(true);
    act(() => first.result.current.clearNotice());
    expect(first.result.current.unanswered).toBe(true);
    expect(first.onMaybeLaunched).toHaveBeenCalledTimes(1);
    expect(first.onLaunched).not.toHaveBeenCalled();
    first.unmount();

    // Cancel and open again: the same request is the same ask.
    const second = renderCheck({ executionId: "hook-run-4" });
    expect(second.result.current.unanswered).toBe(true);
    await waitFor(
      () => expect(second.result.current.canLaunch).toBe(true),
      SLOW,
    );
    await act(() => second.result.current.launch());
    expect(keyOf(1)).toBe(keyOf(0));
    expect(second.onLaunched).toHaveBeenCalledWith("ask-new");
    expect(second.result.current.unanswered).toBe(false);
    second.unmount();

    // Answered: the next launch of it is a new ask.
    const third = renderCheck({ executionId: "hook-run-4" });
    await waitFor(
      () => expect(third.result.current.canLaunch).toBe(true),
      SLOW,
    );
    await act(() => third.result.current.launch());
    expect(keyOf(2)).not.toBe(keyOf(0));
  });

  it("stops saying a launch may have started once its ask is listed", async () => {
    launchAsk.mockRejectedValueOnce({ message: "Network Error" });
    const { result } = renderCheck({ executionId: "hook-run-8" });
    await waitFor(() => expect(result.current.canLaunch).toBe(true), SLOW);
    await act(() => result.current.launch());
    expect(result.current.unanswered).toBe(true);

    noteListed("hook-run-8", []);
    act(() => {
      settleListed("hook-run-8", [["ask-started", requestOfBody(BODY)]]);
    });
    expect(result.current.unanswered).toBe(false);
    // Its key is gone: nothing on screen may still say a press resends it.
    expect(result.current.notice).toBeNull();
  });

  it("keeps the key when a launch is refused as out of date, and checks again", async () => {
    launchAsk
      .mockRejectedValueOnce({ message: "Network Error" })
      .mockRejectedValueOnce({
        statusCode: 409,
        code: "cost_changed",
        message: "The price changed. Check the new one.",
      });
    const { result, onMaybeLaunched } = renderCheck({
      executionId: "hook-run-5",
    });
    await waitFor(() => expect(result.current.canLaunch).toBe(true), SLOW);
    await act(() => result.current.launch());
    await act(() => result.current.launch());

    expect(result.current.notice).toBe("The price changed. Check the new one.");
    expect(onMaybeLaunched).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(2), SLOW);
    await waitFor(() => expect(result.current.canLaunch).toBe(true), SLOW);
    await act(() => result.current.launch());
    expect(keyOf(1)).toBe(keyOf(0));
    expect(keyOf(2)).toBe(keyOf(0));
  });

  it("drops a key the server says was used for another ask, and checks again", async () => {
    launchAsk
      .mockRejectedValueOnce({ message: "Network Error" })
      .mockRejectedValueOnce({
        statusCode: 409,
        code: "launch_key_reused",
        message: "This launch was already used for a different question.",
      });
    const { result } = renderCheck({ executionId: "hook-run-6" });
    await waitFor(() => expect(result.current.canLaunch).toBe(true), SLOW);
    await act(() => result.current.launch());
    await act(() => result.current.launch());

    await waitFor(() => expect(checkAsk).toHaveBeenCalledTimes(2), SLOW);
    await waitFor(() => expect(result.current.canLaunch).toBe(true), SLOW);
    await act(() => result.current.launch());
    expect(keyOf(1)).toBe(keyOf(0));
    expect(keyOf(2)).not.toBe(keyOf(0));
  });

  it("offers the check again only for a failure that may pass unchanged", async () => {
    checkAsk.mockRejectedValueOnce({
      statusCode: 409,
      code: "evidence_unavailable",
      message: "Some calls can't be read right now. Please retry in a moment.",
    });
    const { result } = renderCheck({ executionId: "hook-run-7" });
    await waitFor(() => expect(result.current.error).toMatch(/retry/), SLOW);
    expect(result.current.retryable).toBe(true);

    act(() => result.current.recheck());
    await waitFor(() => expect(result.current.canLaunch).toBe(true), SLOW);
    expect(result.current.error).toBeNull();
  });
});
