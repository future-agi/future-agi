import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { describe, expect, it, vi } from "vitest";
import TaskLivePreview from "../TaskLivePreview";

const read = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  readQuery: read,
  default: { get: read },
  endpoints: {
    project: {
      getSpansForObserveProject: () => "/spans/",
      getObservationSpan: (id) => `/spans/${id}/`,
    },
  },
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: { name: "Test project" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/SpanRowList", () => ({
  default: () => null,
}));

function Harness() {
  const { control } = useForm({
    defaultValues: { rowType: "spans", filters: [], evalsDetails: [] },
  });
  return <TaskLivePreview control={control} projectId="project-1" />;
}

const span = {
  span_id: "span-1",
  trace_id: "trace-1",
  project_id: "project-1",
  start_time: "2026-01-01T12:00:00Z",
  observation_type: "LLM",
  service_name: "test-service",
  input: "Example question",
  output: "Example answer",
  _version: "1",
};

const list = {
  table: [span],
  config: [],
  metadata: { total_rows: 1, has_more: false, next_cursor: null },
};
read.mockImplementation(async (url) => ({
  data: {
    status: true,
    result:
      url === "/spans/"
        ? list
        : { observation_span: { ...span, id: span.span_id } },
  },
}));

describe.each([1440, 390])("Preview overflow at %i px", (width) => {
  it("keeps the cue in a separate row below the padded scroller", async () => {
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <div style={{ width, height: 260 }}>
          <Harness />
        </div>
      </QueryClientProvider>,
    );
    const scroller = screen.getByTestId("row-preview-scroll");
    expect(await within(scroller).findByText("Output")).toBeVisible();
    // jsdom cannot measure layout. Model scrolling with content still below.
    Object.defineProperties(scroller, {
      scrollHeight: { value: 400 },
      clientHeight: { value: 200 },
    });
    fireEvent.scroll(scroller, { target: { scrollTop: 60 } });
    const cue = screen.getByTestId("row-preview-scroll-cue");
    expect(cue).toHaveTextContent("More below");
    expect(scroller.nextElementSibling).toBe(cue);
    expect(cue).not.toHaveStyle({ position: "absolute" });
    expect(scroller).toHaveStyle({ scrollPaddingBottom: "48px" });
    fireEvent.scroll(scroller, { target: { scrollTop: 200 } });
    expect(
      screen.queryByTestId("row-preview-scroll-cue"),
    ).not.toBeInTheDocument();
  });
});
