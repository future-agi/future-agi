import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ prefetch: vi.fn() }));
vi.mock("../../api/topicApi", () => ({
  prefetchTopicDetail: (...args) => h.prefetch(...args),
}));
vi.mock("../LiveTopicDetail", () => ({ default: () => null }));

import { useEarlyTopicRead } from "../earlyTopicRead";

// A topic page's read starts as the hub opens on it, on the page's own key.

const START = "2026-12-12T00:00:00.000Z";
const END = "2026-12-19T00:00:00.000Z";
const read = (topicId, query) =>
  renderHook(() =>
    useEarlyTopicRead("p1", topicId, new URLSearchParams(query), "want"),
  );

beforeEach(() => h.prefetch.mockReset());

describe("a topic page's early read", () => {
  it("starts with the link's window, measure and lens, as the page reads them", () => {
    read("t1", `start=${START}&end=${END}&measure=resolution_rate`);
    expect(h.prefetch).toHaveBeenCalledWith(undefined, "p1", "t1", {
      start: START,
      end: END,
      measure: "resolution_rate",
      compare: "prev7",
      lens: "want",
    });
  });

  it("starts nothing off a topic page, with half a window, with filters or for a report", () => {
    const scope = `start=${START}&end=${END}&measure=resolution_rate`;
    read(null, scope);
    read("t1", `start=${START}&measure=resolution_rate`);
    read("t1", `${scope}&cohort=c1`);
    read("t1", `${scope}&source=report`);
    read("t1", `${scope}&run=r1`);
    expect(h.prefetch).not.toHaveBeenCalled();
  });

  // A link with no window (a topic typed or pasted by its id) no longer
  // waits for the page: it reads what the page opens on, so a topic that
  // is not there says so sooner.
  it("starts a link without a window on the page's default window and measure", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-19T10:20:00.000Z"));
    try {
      renderHook(() =>
        useEarlyTopicRead("p1", "t1", new URLSearchParams(""), "short"),
      );
      read("t2", "");
    } finally {
      vi.useRealTimers();
    }
    expect(h.prefetch).toHaveBeenCalledWith(undefined, "p1", "t1", {
      start: "2026-12-12T11:00:00.000Z",
      end: "2026-12-19T11:00:00.000Z",
      measure: "ended_badly",
      compare: "prev7",
      lens: "short",
    });
    expect(h.prefetch).toHaveBeenCalledWith(undefined, "p1", "t2", {
      start: "2026-12-12T11:00:00.000Z",
      end: "2026-12-19T11:00:00.000Z",
      measure: "resolution_rate",
      compare: "prev7",
      lens: "want",
    });
  });
});
