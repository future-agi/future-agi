import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  useErrorFeedApiParams,
  useErrorFeedStatsParams,
  useErrorFeedStore,
} from "../store";

const DEFAULT_LIST_STATE = {
  searchQuery: "",
  selectedProject: "",
  selectedEnvironment: "",
  selectedStatus: "",
  selectedSeverity: "",
  selectedErrorType: "",
  selectedFixLayer: "",
  selectedSource: "",
  timeRange: "30",
  sortBy: "lastSeen",
  sortDir: "desc",
  page: 0,
  pageSize: 25,
};

describe("Error Feed store", () => {
  afterEach(() => {
    act(() => {
      useErrorFeedStore.setState(DEFAULT_LIST_STATE);
    });
  });

  it("maps severity filter and severity sort to backend query params", () => {
    const { result } = renderHook(() => useErrorFeedApiParams());

    act(() => {
      useErrorFeedStore.getState().setSelectedSeverity("medium");
    });

    expect(result.current).toMatchObject({
      severity: "medium",
      sort_by: "last_seen",
    });

    act(() => {
      useErrorFeedStore.getState().setSortBy("severity");
    });

    expect(result.current).toMatchObject({
      severity: "medium",
      sort_by: "severity",
      sort_dir: "desc",
    });
  });

  it("scopes the stats counts to the same project and time window as the list", () => {
    const { result } = renderHook(() => ({
      list: useErrorFeedApiParams(),
      stats: useErrorFeedStatsParams(),
    }));

    expect(result.current.stats).toEqual({ time_range_days: 30 });
    expect(result.current.list.time_range_days).toBe(30);

    act(() => {
      useErrorFeedStore.setState({ selectedProject: "project-1" });
      useErrorFeedStore.getState().setTimeRange("7");
    });

    expect(result.current.stats).toEqual({
      project_id: "project-1",
      time_range_days: 7,
    });
    expect(result.current.list).toMatchObject(result.current.stats);

    act(() => {
      useErrorFeedStore.getState().setTimeRange("");
    });

    expect(result.current.stats).toEqual({ project_id: "project-1" });
    expect(result.current.list).not.toHaveProperty("time_range_days");
  });
});
