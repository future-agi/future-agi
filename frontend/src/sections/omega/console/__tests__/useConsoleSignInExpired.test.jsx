import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EMBED_STATUS } from "src/sections/omega/embed";
import {
  HEALTHZ_PROBE,
  probeSignInHealthz,
  resetSignInProbe,
} from "src/sections/omega/shared";

import {
  CONFIRM_DELAY_MS,
  POLL_INTERVAL_MS,
  RESUME_COALESCE_MS,
  RESUME_COOLDOWN_MS,
  TRIGGER_STATUSES,
  useConsoleSignInExpired,
} from "../useConsoleSignInExpired";

let visibilityState = "visible";

function setVisibility(state, { dispatch = false } = {}) {
  visibilityState = state;
  if (dispatch) {
    document.dispatchEvent(new Event("visibilitychange"));
  }
}

function createDeferred() {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

const opaqueRedirect = () => ({
  type: "opaqueredirect",
  status: 0,
  ok: false,
  headers: new Headers(),
});

const jsonResponse = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

const htmlResponse = (status = 200) =>
  new Response("<!doctype html><html><body>Sign in</body></html>", {
    status,
    headers: { "content-type": "text/html; charset=utf-8" },
  });

const liveJsonResponse = () => ({
  ok: true,
  status: 200,
  headers: new Headers({ "content-type": "application/json" }),
  json: async () => ({ live: true }),
});

const flush = async () => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
    await Promise.resolve();
    await Promise.resolve();
  });
};

const advance = async (ms) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
    await Promise.resolve();
    await Promise.resolve();
  });
};

const dispatchFocus = async () => {
  await act(async () => {
    window.dispatchEvent(new Event("focus"));
    await vi.advanceTimersByTimeAsync(0);
    await Promise.resolve();
    await Promise.resolve();
  });
};

const dispatchVisibility = async (state) => {
  await act(async () => {
    setVisibility(state, { dispatch: true });
    await vi.advanceTimersByTimeAsync(0);
    await Promise.resolve();
    await Promise.resolve();
  });
};

async function mountHook({ status = EMBED_STATUS.connected, probe } = {}) {
  const view = renderHook((props) => useConsoleSignInExpired(props), {
    initialProps: { status, probe },
  });
  await flush();
  return view;
}

beforeEach(() => {
  vi.useFakeTimers();
  visibilityState = "visible";
  vi.spyOn(document, "visibilityState", "get").mockImplementation(
    () => visibilityState,
  );
});

afterEach(() => {
  resetSignInProbe();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("useConsoleSignInExpired answer state machine", () => {
  it("shows expired only after a second EXPIRED answer 2 seconds later", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

    const view = await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);
    expect(view.result.current.expired).toBe(false);

    await advance(CONFIRM_DELAY_MS - 1);
    expect(probe).toHaveBeenCalledTimes(1);
    expect(view.result.current.expired).toBe(false);

    await advance(1);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(true);
  });

  it("stays hidden on EXPIRED then LIVE, and confirms a later EXPIRED pair", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

    const view = await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);
    expect(view.result.current.expired).toBe(false);

    await advance(CONFIRM_DELAY_MS);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(false);

    view.rerender({ status: EMBED_STATUS.timeout, probe });
    await flush();
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(false);

    await advance(CONFIRM_DELAY_MS);
    expect(probe).toHaveBeenCalledTimes(4);
    expect(view.result.current.expired).toBe(true);
  });

  it.each([HEALTHZ_PROBE.SILENT, HEALTHZ_PROBE.DOWN])(
    "stays hidden on EXPIRED then %s without scheduling another ask",
    async (secondOutcome) => {
      const probe = vi
        .fn()
        .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
        .mockResolvedValueOnce(secondOutcome);

      const view = await mountHook({ probe });
      expect(probe).toHaveBeenCalledTimes(1);
      expect(view.result.current.expired).toBe(false);

      await advance(CONFIRM_DELAY_MS);
      expect(probe).toHaveBeenCalledTimes(2);
      expect(view.result.current.expired).toBe(false);

      await advance(10_000);
      expect(probe).toHaveBeenCalledTimes(2);
      expect(view.result.current.expired).toBe(false);
    },
  );

  it("keeps expired true on EXPIRED while already showing without another 2s ask", async () => {
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.EXPIRED);

    const view = await mountHook({ probe });
    await advance(CONFIRM_DELAY_MS);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(true);

    view.rerender({ status: EMBED_STATUS.timeout, probe });
    await flush();
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(true);

    await advance(CONFIRM_DELAY_MS * 2);
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(true);
  });

  it("drops incoming reasons while a 2s confirm is pending, and still applies the confirm answer", async () => {
    const confirmDeferred = createDeferred();
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockReturnValueOnce(confirmDeferred.promise);

    const view = await mountHook({ status: EMBED_STATUS.connecting, probe });
    expect(probe).toHaveBeenCalledTimes(1);
    expect(view.result.current.expired).toBe(false);

    // Status transitions and resume events during the 2s wait are dropped.
    await advance(500);
    view.rerender({ status: EMBED_STATUS.timeout, probe });
    await flush();
    await advance(200);
    view.rerender({ status: EMBED_STATUS.needsKey, probe });
    await flush();
    await advance(200);
    view.rerender({ status: EMBED_STATUS.refused, probe });
    await flush();
    await advance(100);
    await dispatchFocus();
    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(1);
    expect(view.result.current.expired).toBe(false);

    // At 2s the confirming ask starts; new reasons while it is in flight are
    // also dropped.
    await advance(1000);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(false);

    view.rerender({ status: EMBED_STATUS.connecting, probe });
    await flush();
    view.rerender({ status: EMBED_STATUS.timeout, probe });
    await flush();
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(2);

    // The 2s ask's own answer is never dropped.
    confirmDeferred.resolve(HEALTHZ_PROBE.EXPIRED);
    await flush();
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(true);
  });

  it("schedules only one 2s confirm when an overlapping needsKey check also settles EXPIRED", async () => {
    const sharedFirstAsk = createDeferred();
    const probe = vi
      .fn()
      .mockReturnValueOnce(sharedFirstAsk.promise)
      .mockReturnValueOnce(sharedFirstAsk.promise)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

    const view = await mountHook({ status: EMBED_STATUS.connecting, probe });
    expect(probe).toHaveBeenCalledTimes(1);

    // Frame turns needsKey while the mount ask is still in flight; both
    // callers share the same in-flight promise.
    view.rerender({ status: EMBED_STATUS.needsKey, probe });
    await flush();
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(false);

    // Both overlapping first asks settle EXPIRED; only the first arms the 2s
    // confirm timer while the second is dropped.
    sharedFirstAsk.resolve(HEALTHZ_PROBE.EXPIRED);
    await flush();
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(false);

    await advance(CONFIRM_DELAY_MS - 1);
    expect(probe).toHaveBeenCalledTimes(2);

    await advance(1);
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(true);

    // Confirm no second timer fires afterward.
    await advance(CONFIRM_DELAY_MS);
    expect(probe).toHaveBeenCalledTimes(3);
  });

  it("drops a 60s periodic tick that lands during a pending 2s confirm", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

    const view = await mountHook({ status: EMBED_STATUS.connected, probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(POLL_INTERVAL_MS - 1000);
    view.rerender({ status: EMBED_STATUS.timeout, probe });
    await flush();
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(false);

    // The 60s interval tick arrives 1s into the 2s confirm wait and is dropped.
    await advance(1000);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(false);

    await advance(1000);
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(true);
  });

  it("waits until back in view when hidden during the 2s confirm delay", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

    const view = await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);
    expect(view.result.current.expired).toBe(false);

    await advance(1000);
    await dispatchVisibility("hidden");

    // Past the 2s mark and across a full 60s period while hidden: no ask yet.
    await advance(CONFIRM_DELAY_MS + POLL_INTERVAL_MS);
    expect(probe).toHaveBeenCalledTimes(1);
    expect(view.result.current.expired).toBe(false);

    // Returning to view runs the deferred confirming ask at once.
    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(true);

    // A paired focus event right after visibilitychange coalesces.
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(2);
  });

  it("stays hidden when a confirm deferred while hidden answers LIVE on return", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE);

    const view = await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(500);
    await dispatchVisibility("hidden");
    await advance(CONFIRM_DELAY_MS);
    expect(probe).toHaveBeenCalledTimes(1);

    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(false);
  });

  it("clears the 2s confirm timer and ignores in-flight answers on unmount", async () => {
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.EXPIRED);
    const view = await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    view.unmount();
    await advance(CONFIRM_DELAY_MS + POLL_INTERVAL_MS);
    await dispatchFocus();
    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(1);

    const pending = createDeferred();
    const lateProbe = vi.fn(() => pending.promise);
    const lateView = renderHook((props) => useConsoleSignInExpired(props), {
      initialProps: { status: EMBED_STATUS.connected, probe: lateProbe },
    });
    expect(lateProbe).toHaveBeenCalledTimes(1);

    lateView.unmount();
    pending.resolve(HEALTHZ_PROBE.EXPIRED);
    await advance(CONFIRM_DELAY_MS * 2);
    expect(lateProbe).toHaveBeenCalledTimes(1);
  });

  it("hides expired immediately when LIVE is answered", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE);

    const view = await mountHook({ probe });
    await advance(CONFIRM_DELAY_MS);
    expect(view.result.current.expired).toBe(true);

    view.rerender({ status: EMBED_STATUS.timeout, probe });
    await flush();
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(false);
  });

  it.each([HEALTHZ_PROBE.SILENT, HEALTHZ_PROBE.DOWN])(
    "keeps both hidden and showing states unchanged on %s",
    async (outcome) => {
      const hiddenProbe = vi.fn().mockResolvedValue(outcome);
      const hiddenView = await mountHook({ probe: hiddenProbe });
      expect(hiddenProbe).toHaveBeenCalledTimes(1);
      expect(hiddenView.result.current.expired).toBe(false);

      hiddenView.rerender({ status: EMBED_STATUS.timeout, probe: hiddenProbe });
      await flush();
      expect(hiddenProbe).toHaveBeenCalledTimes(2);
      expect(hiddenView.result.current.expired).toBe(false);
      hiddenView.unmount();

      const showingProbe = vi
        .fn()
        .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
        .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
        .mockResolvedValueOnce(outcome)
        .mockResolvedValueOnce(outcome);
      const showingView = await mountHook({ probe: showingProbe });
      await advance(CONFIRM_DELAY_MS);
      expect(showingView.result.current.expired).toBe(true);

      showingView.rerender({
        status: EMBED_STATUS.timeout,
        probe: showingProbe,
      });
      await flush();
      expect(showingProbe).toHaveBeenCalledTimes(3);
      expect(showingView.result.current.expired).toBe(true);

      await advance(RESUME_COALESCE_MS);
      await dispatchFocus();
      expect(showingProbe).toHaveBeenCalledTimes(4);
      expect(showingView.result.current.expired).toBe(true);
    },
  );

  it("treats a rejecting probe as SILENT and leaves expired true", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockRejectedValueOnce(new Error("probe failed"));

    const view = await mountHook({ probe });
    await advance(CONFIRM_DELAY_MS);
    expect(view.result.current.expired).toBe(true);

    view.rerender({ status: EMBED_STATUS.timeout, probe });
    await flush();
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(true);
  });
});

describe("useConsoleSignInExpired transient failures once shown", () => {
  it.each([
    [
      "a timeout",
      (_url, init, onSignal) => {
        onSignal(init?.signal);
        return new Promise(() => {});
      },
      { advanceMs: 500, expectAborted: true },
    ],
    [
      "a lost connection",
      async () => {
        throw new TypeError("Failed to fetch");
      },
      {},
    ],
    ["a 429 response", async () => jsonResponse({}, 429), {}],
    ["a 502 response", async () => htmlResponse(502), {}],
    ["an HTML page", async () => htmlResponse(200), {}],
  ])(
    "leaves expired true after %s and clears only on LIVE",
    async (_label, failureFetch, { advanceMs = 0, expectAborted = false }) => {
      let capturedSignal = null;
      const onSignal = (signal) => {
        capturedSignal = signal;
      };
      let mode = "expired";
      const fetchImpl = vi.fn((url, init) => {
        if (mode === "expired") return Promise.resolve(opaqueRedirect());
        if (mode === "failure") return failureFetch(url, init, onSignal);
        return Promise.resolve(liveJsonResponse());
      });

      const probe = () =>
        probeSignInHealthz({
          fetchImpl,
          basePath: "/omega/api",
          timeoutMs: 500,
        });

      const view = await mountHook({ probe });
      await advance(CONFIRM_DELAY_MS);
      expect(fetchImpl).toHaveBeenCalledTimes(2);
      expect(view.result.current.expired).toBe(true);

      mode = "failure";
      await advance(RESUME_COALESCE_MS);
      await dispatchFocus();
      expect(fetchImpl).toHaveBeenCalledTimes(3);
      if (advanceMs > 0) {
        await advance(advanceMs);
      }
      if (expectAborted) {
        expect(capturedSignal?.aborted).toBe(true);
      }
      expect(view.result.current.expired).toBe(true);

      mode = "live";
      await advance(RESUME_COALESCE_MS);
      await dispatchFocus();
      expect(fetchImpl).toHaveBeenCalledTimes(4);
      expect(view.result.current.expired).toBe(false);
    },
  );
});

describe("useConsoleSignInExpired mount and status triggers", () => {
  it.each(Object.values(EMBED_STATUS))(
    "asks on mount while in view in status %s",
    async (status) => {
      const probe = vi
        .fn()
        .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
        .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

      const view = await mountHook({ status, probe });
      expect(probe).toHaveBeenCalledTimes(1);

      await advance(CONFIRM_DELAY_MS);
      expect(probe).toHaveBeenCalledTimes(2);
      expect(view.result.current.expired).toBe(true);
    },
  );

  it.each(TRIGGER_STATUSES)(
    "triggers a check on transition to %s regardless of cooldown",
    async (triggerStatus) => {
      const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.LIVE);

      const view = await mountHook({ status: EMBED_STATUS.connected, probe });
      expect(probe).toHaveBeenCalledTimes(1);

      await advance(100);
      view.rerender({ status: triggerStatus, probe });
      await flush();
      expect(probe).toHaveBeenCalledTimes(2);

      // Re-rendering with the same status does not ask again.
      view.rerender({ status: triggerStatus, probe });
      await flush();
      expect(probe).toHaveBeenCalledTimes(2);
    },
  );

  it("triggers across timeout, needsKey, and refused and ignores non-trigger statuses", async () => {
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.LIVE);

    const view = await mountHook({ status: EMBED_STATUS.connected, probe });
    expect(probe).toHaveBeenCalledTimes(1);

    for (const ignored of [
      EMBED_STATUS.connecting,
      EMBED_STATUS.checking,
      EMBED_STATUS.diagnosing,
      EMBED_STATUS.connected,
    ]) {
      view.rerender({ status: ignored, probe });
      await flush();
    }
    expect(probe).toHaveBeenCalledTimes(1);

    for (const [index, status] of [
      EMBED_STATUS.timeout,
      EMBED_STATUS.needsKey,
      EMBED_STATUS.refused,
    ].entries()) {
      view.rerender({ status, probe });
      await flush();
      expect(probe).toHaveBeenCalledTimes(index + 2);
    }
  });

  it("does not ask on a status transition while hidden", async () => {
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.LIVE);

    const view = await mountHook({ status: EMBED_STATUS.connected, probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await dispatchVisibility("hidden");
    view.rerender({ status: EMBED_STATUS.timeout, probe });
    await flush();
    view.rerender({ status: EMBED_STATUS.needsKey, probe });
    await flush();
    view.rerender({ status: EMBED_STATUS.refused, probe });
    await flush();
    expect(probe).toHaveBeenCalledTimes(1);
  });

  it.each(TRIGGER_STATUSES)(
    "asks at once on return within 30s after transitioning to %s while hidden",
    async (triggerStatus) => {
      const probe = vi
        .fn()
        .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE)
        .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE)
        .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
        .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

      const view = await mountHook({ status: EMBED_STATUS.connected, probe });
      expect(probe).toHaveBeenCalledTimes(1);

      await advance(2_000);
      await dispatchVisibility("hidden");

      await advance(4_000);
      view.rerender({ status: triggerStatus, probe });
      await flush();
      expect(probe).toHaveBeenCalledTimes(1);

      // Return within 30s: asks immediately despite cooldown, and a paired
      // focus event within 2s still coalesces.
      await advance(4_000);
      await dispatchVisibility("visible");
      await dispatchFocus();
      expect(probe).toHaveBeenCalledTimes(2);

      // The pending status flag is cleared once triggered, so a later focus
      // within 30s obeys cooldown again.
      await advance(RESUME_COALESCE_MS + 1_000);
      await dispatchFocus();
      expect(probe).toHaveBeenCalledTimes(2);

      // Another hidden transition to the trigger status confirms expiry on
      // return within 30s.
      await advance(1_000);
      await dispatchVisibility("hidden");
      await advance(1_000);
      view.rerender({ status: EMBED_STATUS.connected, probe });
      await flush();
      view.rerender({ status: triggerStatus, probe });
      await flush();
      expect(probe).toHaveBeenCalledTimes(2);

      await advance(3_000);
      await dispatchVisibility("visible");
      expect(probe).toHaveBeenCalledTimes(3);
      expect(view.result.current.expired).toBe(false);

      await advance(CONFIRM_DELAY_MS);
      expect(probe).toHaveBeenCalledTimes(4);
      expect(view.result.current.expired).toBe(true);
    },
  );

  it("waits on a hidden mount (no answer yet) and asks at once on first visibility", async () => {
    setVisibility("hidden");
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

    const view = await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(0);

    // Even inside 30s, no prior answer counts as stale so return asks at once.
    await advance(5_000);
    expect(probe).toHaveBeenCalledTimes(0);

    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(1);
    expect(view.result.current.expired).toBe(false);

    await advance(CONFIRM_DELAY_MS);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(true);
  });

  it("makes no requests across several minutes when mounted hidden until visible", async () => {
    setVisibility("hidden");
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.LIVE);

    await mountHook({ probe });
    await advance(POLL_INTERVAL_MS * 3);
    expect(probe).toHaveBeenCalledTimes(0);

    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(1);
  });
});

describe("useConsoleSignInExpired visibilitychange and focus resume rules", () => {
  it("coalesces visibilitychange and focus within 2 seconds into one check", async () => {
    const pendingResume = createDeferred();
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE)
      .mockReturnValueOnce(pendingResume.promise);

    await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await dispatchVisibility("hidden");
    await advance(RESUME_COOLDOWN_MS + 1000);

    // Return to view starts call 2; keep it pending so lastAnswerAt stays >30s
    // old, proving the 2s coalesce (not the 30s cooldown) absorbs focus.
    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(2);

    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(2);

    await advance(RESUME_COALESCE_MS - 1);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(2);

    pendingResume.resolve(HEALTHZ_PROBE.LIVE);
    await flush();
    expect(probe).toHaveBeenCalledTimes(2);
  });

  it("coalesces focus followed by visibilitychange within 2 seconds into one check", async () => {
    const pendingResume = createDeferred();
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE)
      .mockReturnValueOnce(pendingResume.promise);

    await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(RESUME_COOLDOWN_MS + 1000);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(2);

    await advance(500);
    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(2);

    pendingResume.resolve(HEALTHZ_PROBE.LIVE);
    await flush();
    expect(probe).toHaveBeenCalledTimes(2);
  });

  it("coalesces visibilitychange and focus within 2 seconds while showing, and asks again at 2 seconds", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE);

    const view = await mountHook({ probe });
    await advance(CONFIRM_DELAY_MS);
    expect(view.result.current.expired).toBe(true);

    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(3);

    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(3);

    await advance(RESUME_COALESCE_MS - 1);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(3);

    await advance(1);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(4);
    expect(view.result.current.expired).toBe(false);
  });

  it("enforces the >30s cooldown on resume while not expired", async () => {
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.LIVE);

    await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(15_000);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(1);

    // Exactly 30s is not over 30s, so it does not ask or consume coalesce.
    await advance(RESUME_COOLDOWN_MS - 15_000);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(1);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(2);
  });

  it("does not start a 30s cooldown after SILENT on return, so focus 3s later checks", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE)
      .mockResolvedValueOnce(HEALTHZ_PROBE.SILENT)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

    const view = await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await dispatchVisibility("hidden");
    await advance(RESUME_COOLDOWN_MS + 1_000);

    // Return to view gets SILENT (no answer), which still coalesces within 2s
    // but must not stamp a 30s cooldown.
    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(false);

    await advance(1_000);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(2);

    // 3s after return (past 2s coalesce, well within 30s), focus asks at once.
    await advance(2_000);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(false);

    await advance(CONFIRM_DELAY_MS);
    expect(probe).toHaveBeenCalledTimes(4);
    expect(view.result.current.expired).toBe(true);
  });

  it("clears immediately on LIVE when returning to view within 30 seconds after expiry", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE);

    const view = await mountHook({ probe });
    await advance(CONFIRM_DELAY_MS);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(true);

    // Person leaves to sign in elsewhere and returns 8s later (within 30s).
    await advance(3_000);
    await dispatchVisibility("hidden");
    await advance(5_000);
    await dispatchVisibility("visible");
    await dispatchFocus();

    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(false);
  });

  it("clears immediately on window focus within 30 seconds while showing", async () => {
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE);

    const view = await mountHook({ probe });
    await advance(CONFIRM_DELAY_MS);
    expect(view.result.current.expired).toBe(true);

    await advance(5_000);
    await dispatchFocus();
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(false);
  });

  it("never asks on visibilitychange to hidden", async () => {
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.LIVE);

    await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(RESUME_COOLDOWN_MS + 5_000);
    await dispatchVisibility("hidden");
    expect(probe).toHaveBeenCalledTimes(1);
  });
});

describe("useConsoleSignInExpired 60-second periodic check", () => {
  it("fires every 60 seconds while in view even without window focus", async () => {
    vi.spyOn(document, "hasFocus").mockReturnValue(false);
    const probe = vi
      .fn()
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE)
      .mockResolvedValueOnce(HEALTHZ_PROBE.LIVE)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED)
      .mockResolvedValueOnce(HEALTHZ_PROBE.EXPIRED);

    const view = await mountHook({ status: EMBED_STATUS.connected, probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(POLL_INTERVAL_MS - 1);
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(1);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(view.result.current.expired).toBe(false);

    await advance(POLL_INTERVAL_MS);
    expect(probe).toHaveBeenCalledTimes(3);
    expect(view.result.current.expired).toBe(false);

    await advance(CONFIRM_DELAY_MS);
    expect(probe).toHaveBeenCalledTimes(4);
    expect(view.result.current.expired).toBe(true);
  });

  it("never fires while hidden and resumes polling upon returning to view", async () => {
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.LIVE);

    await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(10_000);
    await dispatchVisibility("hidden");

    await advance(POLL_INTERVAL_MS * 5);
    expect(probe).toHaveBeenCalledTimes(1);

    // Returning after >30s asks once via resume and restarts the 60s interval.
    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(2);

    await advance(POLL_INTERVAL_MS - 1);
    expect(probe).toHaveBeenCalledTimes(2);

    await advance(1);
    expect(probe).toHaveBeenCalledTimes(3);
  });

  it("restarts the 60s interval after a short hide (<30s) without an immediate ask", async () => {
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.LIVE);

    await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(5_000);
    await dispatchVisibility("hidden");
    await advance(10_000);

    await dispatchVisibility("visible");
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(POLL_INTERVAL_MS - 1);
    expect(probe).toHaveBeenCalledTimes(1);

    await advance(1);
    expect(probe).toHaveBeenCalledTimes(2);
  });

  it("stops the 60s interval on unmount", async () => {
    const probe = vi.fn().mockResolvedValue(HEALTHZ_PROBE.LIVE);

    const view = await mountHook({ probe });
    expect(probe).toHaveBeenCalledTimes(1);

    view.unmount();
    await advance(POLL_INTERVAL_MS * 3);
    expect(probe).toHaveBeenCalledTimes(1);
  });
});
