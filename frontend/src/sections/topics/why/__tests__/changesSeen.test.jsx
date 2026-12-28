import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: http.get },
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: true }),
}));

import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import {
  markChangesSeen,
  readChangesSeen,
  useChangesSeen,
  useChangesSummary,
} from "../whyEntry";

// The Reports tab's "N new" counts the week's changes new since this
// browser last opened What changed: the page notes when, and the
// summary read sends it as seen_at.

const SEEN = Date.parse("2026-12-15T09:00:00.000Z");

const wrapper = ({ children }) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    {children}
  </QueryClientProvider>
);

beforeEach(() => {
  window.localStorage.clear();
  http.get.mockReset();
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
});
afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("the changes a browser has seen", () => {
  it("keeps when a project's changes were last opened", () => {
    expect(readChangesSeen("p1")).toBeNull();
    markChangesSeen("p1", SEEN);
    expect(readChangesSeen("p1")).toBe("2026-12-15T09:00:00.000Z");
    expect(readChangesSeen("p2")).toBeNull();
    expect(readChangesSeen(null)).toBeNull();
  });

  it("is read again when the page notes them seen", () => {
    const { result } = renderHook(() => useChangesSeen("p1"));
    expect(result.current).toBeNull();
    act(() => markChangesSeen("p1", SEEN));
    expect(result.current).toBe("2026-12-15T09:00:00.000Z");
    // Another project's visit leaves this one as it was.
    act(() => markChangesSeen("p2", SEEN + 1000));
    expect(result.current).toBe("2026-12-15T09:00:00.000Z");
  });
});

describe("the changes summary", () => {
  const answer = (result) =>
    http.get.mockResolvedValue({ data: { status: true, result } });

  it("counts every change as new before the changes were ever opened", async () => {
    answer({ changes: 4, moved: 1, new_since_last_visit: 4, tooltip: "" });
    const { result } = renderHook(() => useChangesSummary("p1"), { wrapper });
    await waitFor(() => expect(result.current.summary).not.toBeNull());
    expect(result.current.summary).toMatchObject({
      changes: 4,
      fresh: 4,
      seen: null,
    });
    expect(http.get.mock.calls[0][1].params).not.toHaveProperty("seen_at");
  });

  it("keeps its count while it asks again, for the same project alone", async () => {
    answer({ changes: 4, moved: 1, new_since_last_visit: 4, tooltip: "" });
    const client = new QueryClient();
    const { result, rerender } = renderHook(({ id }) => useChangesSummary(id), {
      initialProps: { id: "p1" },
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await waitFor(() => expect(result.current.summary).not.toBeNull());
    // The next answer never comes.
    http.get.mockReturnValue(new Promise(() => {}));
    act(() => markChangesSeen("p1", SEEN));
    await waitFor(() => expect(http.get).toHaveBeenCalledTimes(2));
    expect(result.current.summary).toMatchObject({ changes: 4 });
    rerender({ id: "p2" });
    expect(result.current.summary).toBeNull();
  });

  it("asks for the changes after the last visit, and counts those", async () => {
    markChangesSeen("p1", SEEN);
    answer({ changes: 4, moved: 1, new_since_last_visit: 1, tooltip: "" });
    const { result } = renderHook(() => useChangesSummary("p1"), { wrapper });
    await waitFor(() => expect(result.current.summary).not.toBeNull());
    expect(result.current.summary).toMatchObject({
      changes: 4,
      fresh: 1,
      seen: "2026-12-15T09:00:00.000Z",
    });
    expect(http.get.mock.calls[0][1].params.seen_at).toBe(
      "2026-12-15T09:00:00.000Z",
    );
  });
});
