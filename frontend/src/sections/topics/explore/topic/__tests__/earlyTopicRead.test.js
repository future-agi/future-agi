import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ prefetch: vi.fn(), config: vi.fn() }));
vi.mock("../../api/topicApi", () => ({
  prefetchTopicDetail: (...args) => h.prefetch(...args),
}));
vi.mock("../../api/configApi", () => ({
  fetchTopicsConfig: (...args) => h.config(...args),
}));
vi.mock("../LiveTopicDetail", () => ({ default: () => null }));

import { useEarlyTopicRead } from "../earlyTopicRead";

// A topic page's read starts as the hub opens on it, once Topics settings
// confirm the project is live, on the page's own key.

const START = "2026-12-12T00:00:00.000Z";
const END = "2026-12-19T00:00:00.000Z";
const LIVE = { project_id: "p1", status: "live" };

let client;
function wrapper({ children }) {
  return React.createElement(QueryClientProvider, { client }, children);
}
const read = (topicId, query) =>
  renderHook(
    () => useEarlyTopicRead("p1", topicId, new URLSearchParams(query), "want"),
    { wrapper },
  );

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  h.prefetch.mockReset();
  h.config.mockReset();
  h.config.mockResolvedValue(LIVE);
});

describe("a topic page's early read", () => {
  it("starts with the link's window, measure and lens when Topics is live", async () => {
    read("t1", `start=${START}&end=${END}&measure=resolution_rate`);
    await waitFor(() => expect(h.prefetch).toHaveBeenCalledTimes(1));
    expect(h.config).toHaveBeenCalledWith("p1", expect.anything(), {
      upgradeRefusalHandled: true,
    });
    expect(h.prefetch).toHaveBeenCalledWith(client, "p1", "t1", {
      start: START,
      end: END,
      measure: "resolution_rate",
      compare: "prev7",
      lens: "want",
    });
  });

  it("starts nothing off a topic page, without the whole scope, with filters or for a report", async () => {
    const scope = `start=${START}&end=${END}&measure=resolution_rate`;
    read(null, scope);
    read("t1", "measure=resolution_rate");
    read("t1", `${scope}&cohort=c1`);
    read("t1", `${scope}&source=report`);
    read("t1", `${scope}&run=r1`);
    await Promise.resolve();
    expect(h.config).not.toHaveBeenCalled();
    expect(h.prefetch).not.toHaveBeenCalled();
  });

  it.each(["off", "backfilling", "paused_credits"])(
    "starts no topic prefetch when Topics config status is %s",
    async (status) => {
      h.config.mockResolvedValue({ project_id: "p1", status });
      read("t1", `start=${START}&end=${END}&measure=resolution_rate`);
      await waitFor(() => expect(h.config).toHaveBeenCalledTimes(1));
      await Promise.resolve();
      expect(h.prefetch).not.toHaveBeenCalled();
    },
  );
});
