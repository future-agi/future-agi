import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({ licensed: true }));

import * as apiSurface from "src/api/contracts/api-surface";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({
    allowed: state.licensed,
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
}));

import axios from "src/utils/axios";
import {
  getContractedApiMethods,
  isContractedApiPath,
} from "src/api/contracts/api-surface";
import { setInsightsHubOverride } from "../../insightsHubFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import {
  CHANGE_COUNT_STALE_MS,
  changeWindow,
  countChanges,
  fetchChangeCount,
  useChangeCount,
} from "../useChangeCount";

const PATH = "/tracer/why/events/";
const PROJECT = "p1";
// The clock in every test: between two full hours.
const NOW = Date.parse("2026-12-07T10:20:00Z");

// Three changes in the week before NOW, as the events read returns them,
// and one row without an id.
const EVENTS = {
  sources: [
    { source: "prompt", state: "connected", origin: "Prompt versions" },
    { source: "model", state: "connected", origin: "Model on spans" },
  ],
  events: [
    {
      id: "prompt:support-bot:v24",
      kind: "prompt",
      at: "2026-12-01T22:10:00Z",
      label: "Prompt v2.4",
      ramp: null,
      origin: "Prompt versions",
      ref: "v24",
      diff: null,
    },
    {
      id: "model:gpt-4.1",
      kind: "model",
      at: "2026-12-03T09:00:00Z",
      label: "gpt-4.1",
      ramp: null,
      origin: "Model on spans",
      ref: "",
      diff: null,
    },
    {
      id: "prompt:support-bot:v25",
      kind: "prompt",
      at: "2026-12-06T12:00:00Z",
      label: "Prompt v2.5",
      ramp: null,
      origin: "Prompt versions",
      ref: "v25",
      diff: null,
    },
    { kind: "prompt", label: "no id" },
  ],
};

// The same week with one source out of read budget: the count would be low.
const UNAVAILABLE = {
  ...EVENTS,
  sources: [
    EVENTS.sources[0],
    { source: "model", state: "unavailable", origin: "Model on spans" },
  ],
};

const newClient = () =>
  new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });

function renderCount(projectId = PROJECT, client = newClient()) {
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return {
    ...renderHook(() => useChangeCount(projectId), { wrapper }),
    client,
  };
}

beforeEach(() => {
  state.licensed = true;
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  vi.mocked(axios.get).mockReset();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("the API contract", () => {
  // The count reads through apiPath(), which refuses a path the generated
  // contract does not list. This fails until the backend change that adds
  // the read has regenerated the contract on this branch's base.
  it("lists the events read the count makes", () => {
    expect(isContractedApiPath(PATH)).toBe(true);
  });

  // The path alone is not enough: the count is a GET.
  it("lists a GET for the events read", () => {
    expect(getContractedApiMethods(PATH)).toContain("get");
  });
});

describe("changeWindow", () => {
  it("reads whole hours around the 7 days before now", () => {
    expect(changeWindow(NOW)).toEqual({
      start: "2026-11-30T10:00:00.000Z",
      end: "2026-12-07T11:00:00.000Z",
      since: "2026-11-30T10:20:00.000Z",
    });
  });

  it("keeps a full hour as the end", () => {
    expect(changeWindow(Date.parse("2026-12-07T10:00:00Z"))).toEqual({
      start: "2026-11-30T10:00:00.000Z",
      end: "2026-12-07T10:00:00.000Z",
      since: "2026-11-30T10:00:00.000Z",
    });
  });
});

describe("fetchChangeCount", () => {
  const range = changeWindow(NOW);

  it("counts the events with an id", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { status: true, result: EVENTS },
    });
    await expect(fetchChangeCount(PROJECT, range)).resolves.toBe(3);
    expect(axios.get).toHaveBeenCalledWith(PATH, {
      params: { project_id: PROJECT, start: range.start, end: range.end },
      signal: undefined,
    });
  });
});

// What a read's result counts as, without the read.
describe("countChanges", () => {
  const { since } = changeWindow(NOW);

  it("counts the events with an id", () => {
    expect(countChanges(EVENTS, since)).toBe(3);
  });

  it("counts a change just inside the week, not one just before it", () => {
    const result = {
      sources: EVENTS.sources,
      events: [
        { ...EVENTS.events[0], id: "inside", at: "2026-11-30T10:20:00Z" },
        { ...EVENTS.events[0], id: "before", at: "2026-11-30T10:19:59Z" },
        { ...EVENTS.events[0], id: "no-time", at: undefined },
        { ...EVENTS.events[0], id: "bad-time", at: "not a time" },
      ],
    };
    expect(countChanges(result, since)).toBe(1);
  });

  it.each([
    ["no result", undefined],
    ["a result without a list", { events: null }],
    ["an object for a list", { events: {} }],
  ])("gives no count from %s", (_label, result) => {
    expect(countChanges(result, since)).toBeNull();
  });

  it("says 0 for an empty list", () => {
    expect(countChanges({ sources: [], events: [] }, since)).toBe(0);
  });

  it("still counts when a source is not connected", () => {
    const result = {
      ...EVENTS,
      sources: [
        ...EVENTS.sources,
        { source: "release", state: "not_connected", origin: "Releases" },
      ],
    };
    expect(countChanges(result, since)).toBe(3);
  });

  it("gives no count when a source could not be read", () => {
    expect(countChanges(UNAVAILABLE, since)).toBeNull();
  });
});

describe("useChangeCount", () => {
  it("counts the last week's changes from the events read", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { status: true, result: EVENTS },
    });
    const { result } = renderCount();
    await waitFor(() => expect(result.current.count).toBe(3));
    expect(result.current.isLoading).toBe(false);
    const [url, options] = vi.mocked(axios.get).mock.calls[0];
    expect(url).toBe(PATH);
    // From the hour the week starts in, so its first partial hour is read.
    expect(options.params).toEqual({
      project_id: PROJECT,
      start: "2026-11-30T10:00:00.000Z",
      end: "2026-12-07T11:00:00.000Z",
    });
  });

  it("reads the week's whole first hour but counts only from its start", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        status: true,
        result: {
          sources: EVENTS.sources,
          events: [
            { ...EVENTS.events[0], id: "before", at: "2026-11-30T10:19:59Z" },
            { ...EVENTS.events[0], id: "inside", at: "2026-11-30T10:20:00Z" },
          ],
        },
      },
    });
    const { result } = renderCount();
    await waitFor(() => expect(result.current.count).toBe(1));
    const [url, options] = vi.mocked(axios.get).mock.calls[0];
    expect(url).toBe(PATH);
    expect(options.params).toEqual({
      project_id: PROJECT,
      start: "2026-11-30T10:00:00.000Z",
      end: "2026-12-07T11:00:00.000Z",
    });
  });

  it("is read again only after ten minutes", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { status: true, result: EVENTS },
    });
    const client = newClient();
    const first = renderCount(PROJECT, client);
    await waitFor(() => expect(first.result.current.count).toBe(3));
    first.unmount();

    // Nine minutes on, in the same hour: the count comes from the cache.
    vi.setSystemTime(NOW + 9 * 60 * 1000);
    const fresh = renderCount(PROJECT, client);
    await waitFor(() => expect(fresh.result.current.count).toBe(3));
    expect(axios.get).toHaveBeenCalledTimes(1);
    fresh.unmount();

    // Past ten minutes, still in the same hour: it is read again.
    vi.setSystemTime(NOW + CHANGE_COUNT_STALE_MS + 1000);
    const stale = renderCount(PROJECT, client);
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(stale.result.current.count).toBe(3));
  });

  it("hides a shown count when a later read fails", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { status: true, result: EVENTS },
    });
    const { result, client } = renderCount();
    await waitFor(() => expect(result.current.count).toBe(3));

    vi.mocked(axios.get).mockRejectedValue({ statusCode: 503 });
    await act(() => client.refetchQueries());
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(result.current.count).toBeNull());
    expect(result.current.isLoading).toBe(false);
  });

  it("says 0 for a week with no changes", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { status: true, result: { sources: [], events: [] } },
    });
    const { result } = renderCount();
    await waitFor(() => expect(result.current.count).toBe(0));
  });

  it("hides the count when the read answers 503, without retrying", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 503 });
    const { result } = renderCount();
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.count).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("hides the count when the answer has no list of changes", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { status: true, result: { sources: EVENTS.sources } },
    });
    const { result } = renderCount();
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.count).toBeNull();
  });

  it("hides the count when a source could not be read", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { status: true, result: UNAVAILABLE },
    });
    const { result } = renderCount();
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.count).toBeNull();
  });

  it("hides the count while the path is not contracted", async () => {
    vi.spyOn(apiSurface, "apiPath").mockImplementation((template) => {
      throw new Error(`API path is not in generated contract: ${template}`);
    });
    const { result } = renderCount();
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.count).toBeNull();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it.each([
    [
      "the whyExplainer flag is off",
      () => setWhyExplainerOverride(false),
      PROJECT,
    ],
    ["the hub flag is off", () => setInsightsHubOverride(false), PROJECT],
    [
      "there is no Insights licence",
      () => {
        state.licensed = false;
      },
      PROJECT,
    ],
    ["there is no project", () => {}, null],
  ])("reads and shows nothing when %s", (_label, turnOff, project) => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { status: true, result: EVENTS },
    });
    turnOff();
    const { result } = renderCount(project);
    expect(result.current).toEqual({ count: null, isLoading: false });
    expect(axios.get).not.toHaveBeenCalled();
  });
});
