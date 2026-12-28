import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
const paths = vi.hoisted(() => ({ apiPath: vi.fn() }));
const keys = vi.hoisted(() => ({ invalidateTopics: vi.fn() }));

vi.mock("src/utils/axios", () => ({ default: http }));
vi.mock("src/api/contracts/api-surface", () => ({ apiPath: paths.apiPath }));
vi.mock("../topicsKeys", async () => {
  const actual = await vi.importActual("../topicsKeys");
  return { ...actual, invalidateTopics: keys.invalidateTopics };
});

import { topicsKeys } from "../topicsKeys";
import {
  ALERT_KINDS,
  deleteId,
  saveCall,
  useDeleteTopicAlert,
  useSaveTopicAlert,
  useTopicAlerts,
} from "../alertsApi";

const BODY = {
  project_id: "p1",
  topic_id: "t1",
  lens: "want",
  kind: "measure_below",
  measure: "resolution_rate",
  threshold: 0.85,
  slack_webhook_url: "https://hooks.example.com/x",
  emails: [],
};

let client;
const wrapper = ({ children }) =>
  React.createElement(QueryClientProvider, { client }, children);

beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.spyOn(client, "invalidateQueries");
  paths.apiPath.mockImplementation((template, params = {}) =>
    Object.entries(params).reduce(
      (path, [key, value]) => path.replace(`{${key}}`, value),
      template,
    ),
  );
  http.get.mockResolvedValue({ data: { result: { alerts: [{ id: "a1" }] } } });
  http.post.mockResolvedValue({ data: { result: { alert: { id: "a1" } } } });
  http.patch.mockResolvedValue({ data: { result: { alert: { id: "a1" } } } });
  http.delete.mockResolvedValue({ data: { result: { deleted: true } } });
});

describe("useTopicAlerts", () => {
  it("reads E39 for a topic, keyed by topicsKeys.alerts", async () => {
    const { result } = renderHook(() => useTopicAlerts("p1", "t1"), {
      wrapper,
    });
    await waitFor(() =>
      expect(result.current.data).toEqual({ alerts: [{ id: "a1" }] }),
    );
    expect(paths.apiPath).toHaveBeenCalledWith("/tracer/topics/alerts/");
    expect(http.get.mock.calls[0][1].params).toEqual({
      project_id: "p1",
      topic_id: "t1",
    });
    const [query] = client.getQueryCache().getAll();
    expect(query.queryKey).toEqual(topicsKeys.alerts("p1", "t1"));
  });

  it("reads every alert of the project without a topic", async () => {
    const { result } = renderHook(() => useTopicAlerts("p1", null), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(http.get.mock.calls[0][1].params).toEqual({ project_id: "p1" });
    const [query] = client.getQueryCache().getAll();
    expect(query.queryKey).toEqual(topicsKeys.alerts("p1", null));
  });

  it("reads them again whenever somebody comes back to the page", async () => {
    // The alert is changed or removed in Alerts, where its step leads.
    const open = () =>
      renderHook(() => useTopicAlerts("p1", "t1"), { wrapper });
    const before = open();
    await waitFor(() => expect(before.result.current.isSuccess).toBe(true));
    before.unmount();
    http.get.mockResolvedValueOnce({ data: { result: { alerts: [] } } });
    const after = open();
    await waitFor(() => expect(after.result.current.data.alerts).toEqual([]));
  });

  it("reads nothing without a project", () => {
    renderHook(() => useTopicAlerts(null, "t1"), { wrapper });
    expect(http.get).not.toHaveBeenCalled();
  });
});

describe("useSaveTopicAlert", () => {
  it("posts E40 without an id", async () => {
    const { result } = renderHook(() => useSaveTopicAlert(), { wrapper });
    await act(() => result.current.mutateAsync({ body: BODY }));
    expect(http.post).toHaveBeenCalledWith("/tracer/topics/alerts/", BODY);
    expect(http.patch).not.toHaveBeenCalled();
    expect(client.invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["topics", "p1", "alerts"],
    });
    expect(keys.invalidateTopics).toHaveBeenCalledWith(client, "p1");
  });

  it("takes the flat shape other screens send", async () => {
    const { result } = renderHook(() => useSaveTopicAlert(), { wrapper });
    await act(() => result.current.mutateAsync({ body: BODY, ...BODY }));
    expect(http.post).toHaveBeenCalledWith("/tracer/topics/alerts/", BODY);
  });

  it("patches E41 with an id, sending only what E41 reads", async () => {
    const { result } = renderHook(() => useSaveTopicAlert(), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        alertId: "a1",
        project_id: "p1",
        body: {
          threshold: 0.8,
          slack_webhook_url: "https://hooks.example.com/y",
        },
      }),
    );
    expect(paths.apiPath).toHaveBeenCalledWith(
      "/tracer/topics/alerts/{alert_id}/",
      { alert_id: "a1" },
    );
    expect(http.patch).toHaveBeenCalledWith("/tracer/topics/alerts/a1/", {
      threshold: 0.8,
      slack_webhook_url: "https://hooks.example.com/y",
    });
    expect(http.post).not.toHaveBeenCalled();
    expect(keys.invalidateTopics).toHaveBeenCalledWith(client, "p1");
  });
});

describe("useDeleteTopicAlert", () => {
  it("deletes E42 by id and refreshes", async () => {
    const { result } = renderHook(() => useDeleteTopicAlert(), { wrapper });
    await act(() =>
      result.current.mutateAsync({ alertId: "a1", project_id: "p1" }),
    );
    expect(http.delete).toHaveBeenCalledWith("/tracer/topics/alerts/a1/");
    expect(keys.invalidateTopics).toHaveBeenCalledWith(client, "p1");
  });

  it("takes a bare id too", async () => {
    const { result } = renderHook(() => useDeleteTopicAlert(), { wrapper });
    await act(() => result.current.mutateAsync("a2"));
    expect(http.delete).toHaveBeenCalledWith("/tracer/topics/alerts/a2/");
    expect(client.invalidateQueries).toHaveBeenCalled();
  });
});

describe("helpers", () => {
  it("reads the call from either variable shape", () => {
    expect(
      saveCall({ alert_id: "a1", threshold: 0.5, project_id: "p1" }),
    ).toEqual({
      alertId: "a1",
      body: { threshold: 0.5 },
    });
    expect(saveCall({ body: { ...BODY, stray: 1 } })).toEqual({
      alertId: null,
      body: BODY,
    });
    expect(deleteId("a1")).toBe("a1");
    expect(deleteId({ alert_id: "a2" })).toBe("a2");
  });

  it("names each kind and its threshold unit", () => {
    expect(ALERT_KINDS.volume_jump.unit).toBe("percent");
    expect(ALERT_KINDS.measure_below.unit).toBe("fraction");
    expect(Object.keys(ALERT_KINDS)).toEqual([
      "measure_below",
      "measure_above",
      "measure_drop_points",
      "volume_jump",
      "new_topic",
    ]);
  });
});
