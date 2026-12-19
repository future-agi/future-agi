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

  it("starts nothing off a topic page, without the whole scope, with filters or for a report", () => {
    const scope = `start=${START}&end=${END}&measure=resolution_rate`;
    read(null, scope);
    read("t1", "measure=resolution_rate");
    read("t1", `${scope}&cohort=c1`);
    read("t1", `${scope}&source=report`);
    read("t1", `${scope}&run=r1`);
    expect(h.prefetch).not.toHaveBeenCalled();
  });
});
