import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";

// An opener can say above the tabs why a trace is open, bring what is to be
// read first, or open the trace with the annotation form at hand.

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    isLoading: false,
    data: {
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
    },
  }),
}));
vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("../DrawerToolbar", () => ({
  default: ({ tabs, activeTabId, onTabChange }) =>
    tabs.map(({ id, label }) => (
      <button key={id} type="button" onClick={() => onTabChange(id)}>
        {id === activeTabId ? `${label}, shown` : label}
      </button>
    )),
}));
vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({ default: () => null }));
vi.mock("src/components/traceDetailDrawer/AnnotationSidebarContent", () => ({
  default: ({ sources }) => (
    <div data-testid="annotate">
      {sources.map((source) => source.sourceType).join(",")}
    </div>
  ),
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const show = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
        {...props}
      />
    </QueryClientProvider>,
  );

describe("TraceDetailDrawerV2 notice", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
  });

  it("shows what the opener says, and says nothing without any", () => {
    const { unmount } = show({ notice: "Asha and Ben differ" });
    expect(screen.getByText("Asha and Ben differ")).toBeInTheDocument();
    unmount();
    show();
    expect(screen.queryByText("Asha and Ben differ")).toBeNull();
    expect(screen.queryByTestId("annotate")).toBeNull();
  });

  it("opens with what the opener wants read first, Trace one tab further", () => {
    const front = ({ trace, entries, isLoading }) =>
      `${trace.name}, ${entries.length} spans, ${isLoading}`;
    const { rerender } = show({ front, ariaLabel: "Helpful, 3 of 23" });
    expect(
      screen.getByRole("dialog", { name: "Helpful, 3 of 23" }),
    ).toHaveTextContent("support.reply, 1 spans, false");
    const tab = (name) => screen.getByRole("button", { name });
    expect(tab("Conversation, shown")).toBeInTheDocument();
    fireEvent.click(tab("Trace"));
    expect(screen.queryByText(/support.reply, 1 spans/)).toBeNull();
    expect(tab("Trace, shown")).toBeInTheDocument();
    // The next trace of the list stays with what the reader has chosen.
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <TraceDetailDrawerV2
          traceId="trace-2"
          open
          onClose={vi.fn()}
          projectId="project-1"
          front={front}
        />
      </QueryClientProvider>,
    );
    fireEvent.click(tab("Conversation"));
    expect(screen.getByText(/support.reply, 1 spans/)).toBeInTheDocument();
  });

  it("has one tab, and no name of its own, for any other opener", () => {
    show();
    expect(screen.queryByRole("button", { name: /Conversation/ })).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("opens with the form at hand", () => {
    show({ initialAnnotate: true });
    expect(screen.getByTestId("annotate")).toHaveTextContent("trace");
  });
});
