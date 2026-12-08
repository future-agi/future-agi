import React from "react";
import { act, render } from "@testing-library/react";
import { BrowserRouter, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";
import { createSentryReplay } from "../sentry-replay";
import {
  ReplayRouteGuard,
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
  ])("excludes %s", (path) => {
    expect(isReplayExcludedPath(path)).toBe(true);
    expect(isReplayExcludedPath({ pathname: path })).toBe(true);
  });

  it.each([
    "/dashboard/projects",
    "/dashboard/observe/p1/llm-tracing",
    "/auth/jwt/login",
    "/",
  ])("records %s", (path) => {
    expect(isReplayExcludedPath(path)).toBe(false);
  });

  it.each([undefined, null, 42, {}])("records nothing odd: %s", (value) => {
    expect(isReplayExcludedPath(value)).toBe(false);
  });
});

describe("the recording filter", () => {
  it.each(FRAMES)("drops a type $type frame on an Insights page", (frame) => {
    expect(dropOnExcludedPage(frame, () => "/dashboard/insights/p1/ask")).toBe(
      null,
    );
  });

  it.each(FRAMES)("drops a type $type frame on a sign-in path", (frame) => {
    expect(dropOnExcludedPage(frame, () => "/saml2_auth/acs/")).toBe(null);
  });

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

describe("the route rule", () => {
  it("stops Replay on an excluded page and buffers again once it is left", () => {
    const replay = fakeReplay();
    applyReplayRouteRule("/dashboard/insights/p1", replay);
    applyReplayRouteRule("/dashboard/insights/p1/ask", replay);
    expect(replay.stop).toHaveBeenCalledOnce();
    expect(replay.startBuffering).not.toHaveBeenCalled();
    applyReplayRouteRule("/dashboard/projects", replay);
    expect(replay.startBuffering).toHaveBeenCalledOnce();
  });

  it("never starts a replay it did not stop", () => {
    const replay = fakeReplay();
    applyReplayRouteRule("/dashboard/projects", replay);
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

function Navigate({ to }) {
  const navigate = useNavigate();
  React.useEffect(() => {
    if (to) navigate(to);
  }, [navigate, to]);
  return null;
}

describe("a session crossing onto excluded routes", () => {
  it("records no frames on Insights and sign-in pages, and buffers again after", () => {
    const replay = fakeReplay();
    const getReplay = () => replay;
    const { beforeAddRecordingEvent } = replayOptions();
    const page = (to) => (
      <BrowserRouter>
        <ReplayRouteGuard getReplay={getReplay} />
        <Navigate to={to} />
      </BrowserRouter>
    );

    const view = render(page(null));
    expect(replay.stop).not.toHaveBeenCalled();
    const before = beforeAddRecordingEvent(FRAMES[1]);
    expect(before).not.toBe(null);

    act(() => view.rerender(page("/dashboard/insights/p1/ask?split=a")));
    expect(window.location.pathname).toBe("/dashboard/insights/p1/ask");
    expect(replay.stop).toHaveBeenCalledOnce();
    for (const frame of FRAMES) {
      expect(beforeAddRecordingEvent(frame)).toBe(null);
    }

    act(() => view.rerender(page("/saml2_auth/acs/")));
    expect(replay.stop).toHaveBeenCalledOnce();
    for (const frame of FRAMES) {
      expect(beforeAddRecordingEvent(frame)).toBe(null);
    }

    act(() => view.rerender(page("/dashboard/projects")));
    expect(replay.startBuffering).toHaveBeenCalledOnce();
    expect(beforeAddRecordingEvent(FRAMES[1])).not.toBe(null);
  });
});
