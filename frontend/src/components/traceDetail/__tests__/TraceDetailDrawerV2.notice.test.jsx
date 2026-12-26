import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";

// An opener can say above the tabs why a trace is open, and hand the reader
// the annotation form from there, or open the trace with the form at hand.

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
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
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

  it("shows what the opener says, and opens the form it asks for", () => {
    show({
      notice: ({ annotate }) => (
        <button type="button" onClick={annotate}>
          Add your answer
        </button>
      ),
    });
    expect(screen.queryByTestId("annotate")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Add your answer" }));
    expect(screen.getByTestId("annotate")).toHaveTextContent("trace");
  });

  it("takes plain words too, and says nothing without any", () => {
    const { unmount } = show({ notice: "Asha and Ben differ" });
    expect(screen.getByText("Asha and Ben differ")).toBeInTheDocument();
    unmount();
    show();
    expect(screen.queryByText("Asha and Ben differ")).toBeNull();
    expect(screen.queryByTestId("annotate")).toBeNull();
  });

  it("opens with the form at hand", () => {
    show({ initialAnnotate: true });
    expect(screen.getByTestId("annotate")).toHaveTextContent("trace");
  });
});
