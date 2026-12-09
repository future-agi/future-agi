import React, { useState } from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import TaskLivePreview from "../TaskLivePreview";
import SamplingPolicyEditor from "../SamplingPolicyEditor";
import TaskPanels from "../task_panels";
import { defaultSamplingPolicy } from "../samplingPolicyForm";
import { narrowPreviewStatus } from "../previewCounts";
import { useSamplingPreview } from "../samplingPreviewSummary";

const read = vi.hoisted(() => vi.fn());
const post = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  default: { get: read, post },
  readQuery: read,
  endpoints: {
    project: {
      samplingPreview: () => "/sampling-preview/",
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

const project = "project-1";
const rows = ["First example", "Second example", "Third example"].map(
  (input, index) => ({
    input,
    span_id: `span-${index + 1}`,
    trace_id: `trace-${index + 1}`,
    project_id: project,
    start_time: "2026-01-01T12:00:00Z",
    observation_type: "LLM",
    service_name: "test-service",
    _version: "1",
  }),
);

function Harness({ width }) {
  const { control, getValues } = useForm({
    defaultValues: {
      project,
      rowType: "spans",
      runType: "continuous",
      filters: [],
      samplingPolicy: { ...defaultSamplingPolicy(), default: { target_n: 1 } },
      evalsDetails: [],
    },
  });
  const [estimate] = useSamplingPreview(control);
  const [state, setState] = useState({});
  return (
    <div style={{ width }}>
      <TaskPanels
        narrowStatus={narrowPreviewStatus(project, state, {
          sampling: true,
          estimate,
        })}
        leftPanel={
          <SamplingPolicyEditor control={control} getValues={getValues} />
        }
        rightPanel={
          <TaskLivePreview
            control={control}
            projectId={project}
            onTestStateChange={setState}
          />
        }
      />
    </div>
  );
}
Harness.propTypes = { width: PropTypes.number.isRequired };

afterEach(() => vi.unstubAllGlobals());

describe.each([1440, 390])("Matching row at %i px", (width) => {
  it("keeps examples unnumbered when the sample is smaller than the row browser", async () => {
    vi.stubGlobal("matchMedia", (media) => ({
      media,
      matches: width < 1100,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    read.mockImplementation(async (url, { params }) => {
      if (url === "/spans/") {
        const index = params.cursor
          ? Number(params.cursor.split("-").at(-1))
          : 0;
        const hasMore = index < rows.length - 1;
        return {
          data: {
            status: true,
            result: {
              table: [rows[index]],
              config: [],
              metadata: {
                total_rows: rows.length,
                has_more: hasMore,
                next_cursor: hasMore ? `checkpoint-${index + 1}` : null,
              },
            },
          },
        };
      }
      const row = rows.find((item) => url === `/spans/${item.span_id}/`);
      if (!row) throw new Error(`Unexpected GET ${url}`);
      return {
        data: {
          status: true,
          result: { observation_span: { ...row, id: row.span_id } },
        },
      };
    });
    post.mockResolvedValue({
      data: {
        result: {
          strata: [{ eligible_units: 1, selected_units: 1, selected_rows: 1 }],
          evaluator_count: 0,
        },
      },
    });
    const user = userEvent.setup();
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <Harness width={width} />
      </QueryClientProvider>,
    );
    await user.click(screen.getByRole("button", { name: "Preview sample" }));
    expect(
      await screen.findByLabelText("Sampling preview summary"),
    ).toHaveTextContent("1 conversation · 1 span evaluated");
    if (width === 390) {
      await user.click(screen.getByRole("tab", { name: "Matching row" }));
    }
    const pane = within(screen.getByLabelText("Matching row workspace"));
    for (const [index, row] of rows.entries()) {
      expect(await pane.findByText(row.input)).toBeVisible();
      expect(pane.getByText("Example matching row")).toBeVisible();
      expect(
        screen.getByText("Sample estimate: 1 conversation · 1 span evaluated"),
      ).toBeVisible();
      expect(
        pane.queryByText(/Example \d|rows? match your filters/),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("task-preview-count"),
      ).not.toBeInTheDocument();
      if (index < rows.length - 1) {
        await user.click(pane.getByRole("button", { name: "Next row" }));
      }
    }
    expect(pane.getByRole("button", { name: "Next row" })).toBeDisabled();
  });
});
