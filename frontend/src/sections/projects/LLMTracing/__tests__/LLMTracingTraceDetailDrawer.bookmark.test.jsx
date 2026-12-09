import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  drawerProps: vi.fn(),
  store: {},
}));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ observeId: "project-1" }),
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

import LLMTracingTraceDetailDrawer from "../LLMTracingTraceDetailDrawer";

const lastDrawerProps = () => mocks.drawerProps.mock.lastCall[0];

// The drawer header's bookmark star starts from the list row the trace was
// opened from until the trace detail reports its own bookmark.
describe("LLMTracingTraceDetailDrawer bookmark seed", () => {
  beforeEach(() => {
    mocks.drawerProps.mockClear();
    mocks.store = {
      traceDetailDrawerOpen: { traceId: "trace-2", filters: [] },
      setTraceDetailDrawerOpen: vi.fn(),
      visibleTraces: [
        { traceId: "trace-1", projectId: "project-1", bookmarked: false },
        { traceId: "trace-2", projectId: "project-1", bookmarked: true },
      ],
    };
  });

  it("passes the open row's bookmark to the drawer", () => {
    render(<LLMTracingTraceDetailDrawer refreshGrid={vi.fn()} />);

    expect(lastDrawerProps().bookmarked).toBe(true);
  });

  it("passes no bookmark when the open trace is not a listed row", () => {
    mocks.store.traceDetailDrawerOpen = { traceId: "trace-9", filters: [] };

    render(<LLMTracingTraceDetailDrawer refreshGrid={vi.fn()} />);

    expect(lastDrawerProps().bookmarked).toBeUndefined();
  });
});
