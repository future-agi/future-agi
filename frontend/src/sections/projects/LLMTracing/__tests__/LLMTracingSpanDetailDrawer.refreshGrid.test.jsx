import React from "react";
import { act } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  params: {},
  drawerProps: vi.fn(),
  store: {},
}));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => mocks.params,
}));

vi.mock("../states", () => ({
  useLLMTracingStoreShallow: (selector) => selector(mocks.store),
}));

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: (props) => {
    mocks.drawerProps(props);
    return null;
  },
}));

import LLMTracingSpanDetailDrawer from "../LLMTracingSpanDetailDrawer";
import { ANNOTATION_FOLLOW_UP_REFRESH_DELAY_MS } from "../useAnnotationGridRefresh";

const lastDrawerProps = () => mocks.drawerProps.mock.lastCall[0];

// SpanGrid renders <LLMTracingSpanDetailDrawer refreshGrid={refreshGrid} />.
// A saved annotation in TraceDetailDrawerV2 calls refreshParentGrid so the
// AG Grid server-side row cache reloads the span row's annotation column;
// the Traces tab wrapper already forwards it.
describe("LLMTracingSpanDetailDrawer grid refresh after annotation", () => {
  beforeEach(() => {
    mocks.drawerProps.mockClear();
    mocks.params = { observeId: "project-1" };
    mocks.store = {
      spanDetailDrawerOpen: {
        trace_id: "trace-1",
        span_id: "span-1",
        filters: [],
        fromSpansView: true,
      },
      setSpanDetailDrawerOpen: vi.fn(),
      visibleSpanTraces: [{ traceId: "trace-1", projectId: "project-1" }],
    };
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("forwards refreshGrid to the drawer as refreshParentGrid", () => {
    const refreshGrid = vi.fn();

    render(<LLMTracingSpanDetailDrawer refreshGrid={refreshGrid} />);

    expect(lastDrawerProps().refreshParentGrid).toEqual(expect.any(Function));
    act(() => lastDrawerProps().refreshParentGrid());
    expect(refreshGrid).toHaveBeenCalledTimes(1);
    expect(refreshGrid).toHaveBeenCalledWith();
  });

  it("refreshes the Spans grid when the drawer reports a saved annotation", () => {
    const refreshGrid = vi.fn();

    render(<LLMTracingSpanDetailDrawer refreshGrid={refreshGrid} />);

    act(() => lastDrawerProps().refreshParentGrid());
    expect(refreshGrid).toHaveBeenCalledTimes(1);
  });

  // `trajectdb pg-mirror` copies the score to TrajectDB in batches, so the
  // first refresh can still read "-". Grid auto-refresh is off by default, so
  // the drawer must re-read on its own: once, and without polling.
  it("re-reads the Spans grid once after the score can reach TrajectDB", () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const refreshGrid = vi.fn();

    render(<LLMTracingSpanDetailDrawer refreshGrid={refreshGrid} />);

    act(() => lastDrawerProps().refreshParentGrid());
    expect(refreshGrid.mock.calls).toEqual([[]]);

    act(() => {
      vi.advanceTimersByTime(ANNOTATION_FOLLOW_UP_REFRESH_DELAY_MS);
    });
    // The follow-up keeps the current rows on screen instead of purging.
    expect(refreshGrid.mock.calls).toEqual([[], [false]]);

    act(() => {
      vi.advanceTimersByTime(60000);
    });
    expect(refreshGrid).toHaveBeenCalledTimes(2);
  });

  it("restarts the follow-up on a second save instead of stacking them", () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const refreshGrid = vi.fn();

    render(<LLMTracingSpanDetailDrawer refreshGrid={refreshGrid} />);

    act(() => lastDrawerProps().refreshParentGrid());
    act(() => {
      vi.advanceTimersByTime(ANNOTATION_FOLLOW_UP_REFRESH_DELAY_MS - 1);
    });
    act(() => lastDrawerProps().refreshParentGrid());
    act(() => {
      vi.advanceTimersByTime(ANNOTATION_FOLLOW_UP_REFRESH_DELAY_MS - 1);
    });
    // The first save's follow-up never ran; the second save's is still due.
    expect(refreshGrid.mock.calls).toEqual([[], []]);
    act(() => {
      vi.advanceTimersByTime(70000);
    });
    expect(refreshGrid.mock.calls).toEqual([[], [], [false]]);
  });

  it("stops the follow-up when the Spans grid unmounts", () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const refreshGrid = vi.fn();

    const { unmount } = render(
      <LLMTracingSpanDetailDrawer refreshGrid={refreshGrid} />,
    );

    act(() => lastDrawerProps().refreshParentGrid());
    expect(refreshGrid).toHaveBeenCalledTimes(1);
    unmount();
    act(() => {
      vi.advanceTimersByTime(70000);
    });
    expect(refreshGrid).toHaveBeenCalledTimes(1);
  });
});
