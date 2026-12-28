import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import ErrorFeedFilters from "../components/ErrorFeedFilters";
import { useErrorFeedStore } from "../store";

vi.mock("src/api/errorFeed/error-feed", () => ({
  useUpdateErrorFeedIssue: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

describe("ErrorFeedFilters search debounce", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    useErrorFeedStore.setState({
      searchQuery: "",
      selectedProject: "",
      selectedStatus: "",
      selectedSeverity: "",
      selectedFixLayer: "",
      selectedSource: "",
      page: 0,
      filtersClearedCount: 0,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("debounces rapid typing into a single store searchQuery update after 300ms", () => {
    const spy = vi.fn();
    const unsub = useErrorFeedStore.subscribe((state, prev) => {
      if (state.searchQuery !== prev.searchQuery) {
        spy(state.searchQuery);
      }
    });

    render(<ErrorFeedFilters selected={[]} onClearSelection={vi.fn()} />);
    const input = screen.getByPlaceholderText("Search errors");

    for (const partial of ["t", "ti", "tim", "time", "timeout error"]) {
      fireEvent.change(input, { target: { value: partial } });
      act(() => {
        vi.advanceTimersByTime(50);
      });
    }

    expect(input).toHaveValue("timeout error");
    expect(useErrorFeedStore.getState().searchQuery).toBe("");
    expect(spy).not.toHaveBeenCalled();

    act(() => {
      vi.advanceTimersByTime(250);
    });

    expect(useErrorFeedStore.getState().searchQuery).toBe("timeout error");
    expect(spy).toHaveBeenCalledTimes(1);
    expect(spy).toHaveBeenCalledWith("timeout error");
    unsub();
  });

  it("cancels a pending debounced search when clearFilters() runs", () => {
    render(<ErrorFeedFilters selected={[]} onClearSelection={vi.fn()} />);
    const input = screen.getByPlaceholderText("Search errors");

    fireEvent.change(input, { target: { value: "timeout" } });
    expect(input).toHaveValue("timeout");

    act(() => {
      useErrorFeedStore.getState().clearFilters();
    });
    expect(input).toHaveValue("");

    act(() => {
      vi.advanceTimersByTime(400);
    });
    expect(useErrorFeedStore.getState().searchQuery).toBe("");
  });
});
