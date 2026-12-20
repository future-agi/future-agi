import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";
import { createSentryReplay } from "../sentry-replay";
import { processInsightsReplayEvent } from "../insights-telemetry";
import {
  applyReplayRouteRule,
  dropOnExcludedPage,
  isReplayExcludedPath,
  resetReplayRouteRule,
} from "../sentry-replay-routes";

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn(() => ({ name: "Replay" })),
}));

const FRAMES = [
  { type: 2, timestamp: 1, data: { node: { id: 1 } } },
  { type: 3, timestamp: 2, data: { source: 2, id: 7 } },
  { type: 4, timestamp: 3, data: { href: "https://app.invalid/x?split=a" } },
  {
    type: 5,
    timestamp: 4,
    data: {
      tag: "breadcrumb",
      payload: { category: "ui.click", message: "button[title=Prompt A]" },
    },
  },
];

function replayOptions() {
  vi.mocked(replayIntegration).mockClear();
  createSentryReplay();
  return vi.mocked(replayIntegration).mock.calls[0][0];
}

function fakeReplay() {
  return {
    stop: vi.fn(() => Promise.resolve()),
    startBuffering: vi.fn(),
  };
}

beforeEach(() => {
  resetReplayRouteRule();
  window.history.replaceState(null, "", "/dashboard/projects");
});
afterEach(() => {
  window.history.replaceState(null, "", "/");
});

describe("pages Sentry Replay does not record", () => {
  it.each([
    "/dashboard/insights",
    "/dashboard/insights/p1/reports",
    "/Dashboard/Insights/p1/ask/",
    "/dashboard/observe/p1/insights",
    "/dashboard/observe/p1/ask?split=a",
    "/saml2_auth",
    "/saml2_auth/acs/",
    "https://app.invalid/saml2_auth",
    "https://app.invalid/saml2_auth/acs/?SAMLResponse=x",
    "https://app.invalid/dashboard/insights/p1/ask?split=a",
    "/dashboard/studio",
    "/dashboard/studio/",
    "/dashboard/console/remix/abc123",
    "/Dashboard/Console?tab=runs",
    "/dashboard/omega/studio/p1",
    "/dashboard/omega/console#t=x",
    "https://app.invalid/dashboard/console/remix/abc123",
  ])("excludes %s", (path) => {
    expect(isReplayExcludedPath(path)).toBe(true);
    expect(isReplayExcludedPath({ pathname: path })).toBe(true);
  });

  it.each([
    "/dashboard/projects",
    "/dashboard/observe/p1/llm-tracing",
    "/auth/jwt/login",
    "/",
    "https://app.invalid/dashboard/projects?saml2_auth=1",
    "/dashboard/studios",
    "/dashboard/consoles/x",
    "/dashboard/projects?next=/dashboard/console",
  ])("records %s", (path) => {
    expect(isReplayExcludedPath(path)).toBe(false);
  });

  it.each([undefined, null, 42, {}])("records nothing odd: %s", (value) => {
    expect(isReplayExcludedPath(value)).toBe(false);
  });
});

describe("the recording filter", () => {
  // rrweb snapshot and meta frames (types 2 and 4) do not normally reach this
  // hook; those rows are defensive. The segment drop below covers them.
  it.each(FRAMES)("drops a type $type frame on an Insights page", (frame) => {
    expect(dropOnExcludedPage(frame, () => "/dashboard/insights/p1/ask")).toBe(
      null,
    );
  });

  it.each(FRAMES)("drops a type $type frame on a sign-in path", (frame) => {
    expect(dropOnExcludedPage(frame, () => "/saml2_auth/acs/")).toBe(null);
  });

  it.each(FRAMES)(
    "drops a type $type frame on an Omega frame page",
    (frame) => {
      expect(
        dropOnExcludedPage(frame, () => "/dashboard/console/remix/t1"),
      ).toBe(null);
    },
  );

  it("keeps a frame on any other page", () => {
    const frame = FRAMES[1];
    expect(dropOnExcludedPage(frame, () => "/dashboard/projects")).toBe(frame);
  });

  it("drops the frame when the page cannot be read", () => {
    const unreadable = () => {
      throw new Error("no location");
    };
    expect(dropOnExcludedPage(FRAMES[0], unreadable)).toBe(null);
  });
});

function deferred() {
  let resolve;
  const promise = new Promise((done) => (resolve = done));
  return { promise, resolve };
}

describe("the route rule", () => {
  it("stops Replay on an excluded page and buffers again once it is left", async () => {
    const replay = fakeReplay();
    await applyReplayRouteRule("/dashboard/insights/p1", replay);
    await applyReplayRouteRule("/dashboard/insights/p1/ask", replay);
    expect(replay.stop).toHaveBeenCalledOnce();
    expect(replay.startBuffering).not.toHaveBeenCalled();
    await applyReplayRouteRule("/dashboard/projects", replay);
    expect(replay.startBuffering).toHaveBeenCalledOnce();
  });

  it("buffers again only after the stop has finished", async () => {
    const replay = fakeReplay();
    const stop = deferred();
    replay.stop.mockReturnValueOnce(stop.promise);
    applyReplayRouteRule("/dashboard/insights/p1", replay);
    const leaving = applyReplayRouteRule("/dashboard/projects", replay);
    await Promise.resolve();
    expect(replay.startBuffering).not.toHaveBeenCalled();
    stop.resolve();
    await leaving;
    expect(replay.startBuffering).toHaveBeenCalledOnce();
  });

  it("does not buffer if an excluded page opens again while stopping", async () => {
    const replay = fakeReplay();
    const stop = deferred();
    replay.stop.mockReturnValueOnce(stop.promise);
    applyReplayRouteRule("/dashboard/insights/p1", replay);
    const leaving = applyReplayRouteRule("/dashboard/projects", replay);
    applyReplayRouteRule("/saml2_auth/acs/", replay);
    stop.resolve();
    await leaving;
    expect(replay.startBuffering).not.toHaveBeenCalled();
  });

  it("restarts once, after the last stop, across two visits", async () => {
    const replay = fakeReplay();
    const first = deferred();
    const second = deferred();
    replay.stop
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);
    applyReplayRouteRule("/dashboard/insights/p1", replay);
    const leaveFirst = applyReplayRouteRule("/dashboard/projects", replay);
    applyReplayRouteRule("/dashboard/insights/p1/ask", replay);
    const leaveSecond = applyReplayRouteRule("/dashboard/projects", replay);
    first.resolve();
    await leaveFirst;
    expect(replay.startBuffering).not.toHaveBeenCalled();
    second.resolve();
    await leaveSecond;
    expect(replay.stop).toHaveBeenCalledTimes(2);
    expect(replay.startBuffering).toHaveBeenCalledOnce();
  });

  it("settles without an error when buffering again throws", async () => {
    const replay = fakeReplay();
    replay.startBuffering.mockImplementation(() => {
      throw new Error("cannot buffer");
    });
    await applyReplayRouteRule("/dashboard/insights/p1", replay);
    await expect(
      applyReplayRouteRule("/dashboard/projects", replay),
    ).resolves.toBeUndefined();
  });

  it("stops Replay on an Omega frame page and buffers again once it is left", async () => {
    const replay = fakeReplay();
    await applyReplayRouteRule("/dashboard/console", replay);
    await applyReplayRouteRule("/dashboard/console/remix/t1", replay);
    expect(replay.stop).toHaveBeenCalledOnce();
    expect(replay.startBuffering).not.toHaveBeenCalled();
    await applyReplayRouteRule("/dashboard/projects", replay);
    expect(replay.startBuffering).toHaveBeenCalledOnce();
  });

  it("never starts a replay it did not stop", async () => {
    const replay = fakeReplay();
    await applyReplayRouteRule("/dashboard/projects", replay);
    expect(replay.stop).not.toHaveBeenCalled();
    expect(replay.startBuffering).not.toHaveBeenCalled();
  });

  it("does nothing without Replay", () => {
    expect(() => applyReplayRouteRule("/dashboard/insights")).not.toThrow();
  });

  it("survives a Replay that throws", () => {
    const replay = {
      stop: vi.fn(() => {
        throw new Error("stopped");
      }),
      startBuffering: vi.fn(),
    };
    expect(() =>
      applyReplayRouteRule("/dashboard/insights", replay),
    ).not.toThrow();
  });
});

// A Replay stand-in that flushes what it recorded when it is stopped, the way
// a session-mode replay can. Each segment goes through the event processor
// Sentry runs before sending a replay_event.
function flushingReplay() {
  const sent = [];
  const visited = [];
  const flush = () => {
    if (!visited.length) return;
    const segment = {
      type: "replay_event",
      urls: [...visited],
      request: { url: visited[visited.length - 1] },
    };
    visited.length = 0;
    const result = processInsightsReplayEvent(segment, {});
    if (result) sent.push(result);
  };
  return {
    sent,
    record: (path) => visited.push(`https://app.invalid${path}`),
    replay: {
      stop: vi.fn(() => Promise.resolve(flush())),
      startBuffering: vi.fn(),
      flush,
    },
  };
}

describe("a session on excluded routes", () => {
  it("sends no segment that lists an Omega frame page", async () => {
    const { sent, record, replay } = flushingReplay();
    record("/dashboard/projects");
    record("/dashboard/console/remix/t1");
    replay.flush();
    expect(sent).toEqual([]);
  });

  it("sends no segment from a first load straight onto an Insights page", async () => {
    // Replay is added first and records the page (meta href with the query)
    // before the route rule stops it, as AfterFirstPaint does.
    const path = "/dashboard/insights/p1/ask?split=a";
    window.history.replaceState(null, "", path);
    const { sent, record, replay } = flushingReplay();
    record(path);
    await applyReplayRouteRule(window.location.pathname, replay);
    expect(replay.stop).toHaveBeenCalledOnce();
    expect(sent).toEqual([]);
  });

  it("sends no segment from a first load straight onto a sign-in protocol page", async () => {
    const path = "/saml2_auth/acs/?SAMLResponse=example";
    window.history.replaceState(null, "", path);
    const { sent, record, replay } = flushingReplay();
    record(path);
    await applyReplayRouteRule(window.location.pathname, replay);
    expect(replay.stop).toHaveBeenCalledOnce();
    expect(sent).toEqual([]);
  });

  it("drops a segment that visited an Insights page after the page is left", async () => {
    const { sent, record, replay } = flushingReplay();
    record("/dashboard/projects");
    record("/dashboard/insights/p1/reports?topic=a");
    window.history.replaceState(null, "", "/dashboard/projects");
    replay.flush();
    expect(sent).toEqual([]);
  });

  it("keeps a segment from other pages, and buffers again after leaving", async () => {
    const { sent, record, replay } = flushingReplay();
    await applyReplayRouteRule("/dashboard/insights/p1", replay);
    window.history.replaceState(null, "", "/dashboard/projects");
    await applyReplayRouteRule("/dashboard/projects", replay);
    expect(replay.startBuffering).toHaveBeenCalledOnce();
    record("/dashboard/projects");
    replay.flush();
    expect(sent).toHaveLength(1);
    expect(sent[0].urls).toEqual(["https://app.invalid/dashboard/projects"]);
  });

  it("drops every frame through the recording hook while an excluded page is open", () => {
    const { beforeAddRecordingEvent } = replayOptions();
    window.history.replaceState(null, "", "/dashboard/projects");
    expect(beforeAddRecordingEvent(FRAMES[1])).not.toBe(null);
    for (const path of ["/dashboard/insights/p1/ask", "/saml2_auth/acs/"]) {
      window.history.replaceState(null, "", path);
      expect(beforeAddRecordingEvent(FRAMES[1])).toBe(null);
      expect(beforeAddRecordingEvent(FRAMES[3])).toBe(null);
    }
  });
});
