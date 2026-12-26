import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  drawerProps: vi.fn(),
  store: {
    traceDetailDrawerOpen: { traceId: "trace-1", filters: [] },
    setTraceDetailDrawerOpen: () => {},
    visibleTraces: [{ traceId: "trace-1", projectId: "project-1" }],
  },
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

// The trace list's drawer is the host that turns on Delete trace, and hands
// over its grid refresh so a deleted trace leaves the list.
describe("LLMTracingTraceDetailDrawer delete", () => {
  it("turns on Delete trace and passes the list refresh", () => {
    const refreshGrid = vi.fn();
    render(<LLMTracingTraceDetailDrawer refreshGrid={refreshGrid} />);

    expect(mocks.drawerProps.mock.lastCall[0]).toMatchObject({
      allowDelete: true,
      projectId: "project-1",
      refreshParentGrid: refreshGrid,
    });
  });
});
