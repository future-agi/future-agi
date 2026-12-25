import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { useCallTraceTags } from "../useCallTraceTags";

const mocks = vi.hoisted(() => ({
  useGetTraceDetail: vi.fn(),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.useGetTraceDetail(...args),
}));

describe("useCallTraceTags", () => {
  beforeEach(() => {
    mocks.useGetTraceDetail.mockReset();
    mocks.useGetTraceDetail.mockReturnValue({
      data: undefined,
      isSuccess: false,
      isPlaceholderData: false,
    });
  });

  it("returns stored trace tags and ready=true for Observe calls when trace detail succeeds", () => {
    const storedTags = [
      { name: "A", color: "#888" },
      { name: "B", color: "#888" },
    ];
    mocks.useGetTraceDetail.mockReturnValue({
      data: { trace: { tags: storedTags } },
      isSuccess: true,
      isPlaceholderData: false,
    });

    const { result } = renderHook(() =>
      useCallTraceTags({
        module: "project",
        trace_id: "t1",
        project_id: "p1",
      }),
    );

    expect(mocks.useGetTraceDetail).toHaveBeenCalledWith("t1", {
      projectId: "p1",
    });
    expect(result.current).toEqual({ tags: storedTags, ready: true });
  });

  it("returns a stable empty array and ready=false when loading, errored, placeholder, or missing tags", () => {
    const cases = [
      { data: undefined, isLoading: true, isSuccess: false },
      { data: undefined, isError: true, isSuccess: false },
      {
        data: { trace: { tags: [{ name: "stale" }] } },
        isSuccess: true,
        isPlaceholderData: true,
      },
      { data: { trace: {} }, isSuccess: true, isPlaceholderData: false },
    ];

    let firstEmptyRef;
    for (const queryState of cases) {
      mocks.useGetTraceDetail.mockReturnValue(queryState);
      const { result, rerender } = renderHook(() =>
        useCallTraceTags({
          module: "project",
          trace_id: "t1",
          project_id: "p1",
        }),
      );
      expect(result.current.ready).toBe(false);
      expect(result.current.tags).toEqual([]);
      const refBefore = result.current.tags;
      rerender();
      expect(result.current.tags).toBe(refBefore);
      if (!firstEmptyRef) {
        firstEmptyRef = refBefore;
      } else {
        expect(refBefore).toBe(firstEmptyRef);
      }
    }
  });

  it("passes projectId=undefined for shared Observe views without project_id", () => {
    mocks.useGetTraceDetail.mockReturnValue({
      data: { trace: { tags: [{ name: "shared" }] } },
      isSuccess: true,
      isPlaceholderData: false,
    });

    const { result } = renderHook(() =>
      useCallTraceTags({
        module: "project",
        trace_id: "t1",
      }),
    );

    expect(mocks.useGetTraceDetail).toHaveBeenCalledWith("t1", {
      projectId: undefined,
    });
    expect(result.current).toEqual({
      tags: [{ name: "shared" }],
      ready: true,
    });
  });

  it("skips trace detail fetch and returns read-only payload tags for simulate calls", () => {
    const simTags = [{ name: "A" }];

    const { result } = renderHook(() =>
      useCallTraceTags({
        module: "simulate",
        trace_id: "t1",
        tags: simTags,
      }),
    );

    expect(mocks.useGetTraceDetail).toHaveBeenCalledWith(null, {
      projectId: undefined,
    });
    expect(result.current).toEqual({ tags: simTags, ready: false });
  });
});
