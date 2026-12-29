import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";

// A drawer that closes slides out with what it showed, and holds nothing of it
// afterwards.

const mocks = vi.hoisted(() => ({ getTraceDetail: vi.fn() }));
vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));
vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({
  default: ({ entry }) => (
    <div data-testid="span">{entry.observation_span.name}</div>
  ),
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const DETAIL = {
  trace: { id: "trace-1", name: "support.reply", tags: [] },
  observation_spans: [
    {
      observation_span: {
        id: "span-root",
        trace: "trace-1",
        name: "support.reply",
        observation_type: "agent",
        start_time: "2026-12-14T11:08:13Z",
      },
      children: [],
    },
  ],
};
const EMPTY = "Select a span to view details";

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  mocks.getTraceDetail.mockReset();
  // As the query answers: nothing without a trace to ask for.
  mocks.getTraceDetail.mockImplementation((traceId) => ({
    isLoading: false,
    data: traceId ? DETAIL : undefined,
  }));
});

describe("TraceDetailDrawerV2 closing", () => {
  it("keeps what it showed until it has slid out, and asks for nothing", async () => {
    const client = new QueryClient();
    const drawer = (open) => (
      <QueryClientProvider client={client}>
        <TraceDetailDrawerV2
          traceId="trace-1"
          open={open}
          onClose={vi.fn()}
          projectId="project-1"
        />
      </QueryClientProvider>
    );
    const { rerender } = render(drawer(true));
    expect(screen.getByTestId("span")).toHaveTextContent("support.reply");

    rerender(drawer(false));
    expect(screen.getByTestId("span")).toHaveTextContent("support.reply");
    expect(screen.queryByText(EMPTY)).toBeNull();
    expect(mocks.getTraceDetail.mock.lastCall[0]).toBeNull();

    await waitFor(() => expect(screen.queryByTestId("span")).toBeNull());

    // Opened again it is there at once.
    rerender(drawer(true));
    expect(screen.getByTestId("span")).toHaveTextContent("support.reply");
  });
});
