/* eslint-disable react/prop-types */
// The Matching row leads with readable fields. Raw ids, the raw span name and
// the observation type sit behind a collapsed Details toggle, and the header
// count comes from the one sampling estimate the form shows.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useForm } from "react-hook-form";
import { beforeEach, describe, expect, it, vi } from "vitest";
import TaskLivePreview from "../TaskLivePreview";
import { defaultSamplingPolicy } from "../samplingPolicyForm";
import { useSamplingPreview } from "../samplingPreviewSummary";
import { narrowPreviewStatus } from "../previewCounts";

const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  readQuery: axiosGetMock,
  default: { get: axiosGetMock },
  endpoints: {
    project: {
      getSpansForObserveProject: () => "/tracer/observe-project-spans/",
      getTracesForObserveProject: () => "/tracer/observe-project-traces/",
      projectSessionList: () => "/tracer/project-session-list/",
      getTrace: (id) => `/tracer/trace/${id}/`,
      getObservationSpan: (id) => `/tracer/span/${id}/`,
      traceSession: "/tracer/trace-session/",
      getCallLogs: "/tracer/call-logs/",
      getVoiceCallDetail: "/tracer/voice-call-detail/",
    },
  },
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({
    data: { name: "Support bot", source: "api" },
    isSuccess: true,
    isError: false,
    isFetching: false,
    refetch: () => {},
  }),
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="icon" />,
}));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => <span>json value</span>,
}));
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => <div>eval result</div>,
}));
vi.mock("src/sections/evals/components/SpanRowList", () => ({
  default: () => <div>span rows</div>,
}));

const PROJECT_ID = "0b7c2a7e-5f7d-4c55-9a43-3f0f5d1c2b9e";
const SPAN_ID = "faf1631e9a8b7c6d";
const TRACE_ID = "e93b0dcc1a2b3c4d5e6f7a8b9c0d1e2f";
const SPAN_ROW = {
  span_id: SPAN_ID,
  trace_id: TRACE_ID,
  project_id: PROJECT_ID,
  project: PROJECT_ID,
  start_time: "2026-11-26T06:06:48Z",
  end_time: "2026-11-26T06:06:48Z",
  name: "support_agent",
  observation_type: "agent",
  service_name: "support-bot",
  parent_span_id: null,
  input: "The reset link expired.",
  output: "I have sent you a new one.",
  _version: "1",
};

const read = async (url) => {
  if (url === "/tracer/observe-project-spans/")
    return {
      data: {
        status: true,
        result: {
          table: [SPAN_ROW],
          metadata: { total_rows: 1, has_more: false, next_cursor: null },
          config: [],
        },
      },
    };
  if (url.startsWith("/tracer/span/"))
    return {
      data: {
        status: true,
        result: { observation_span: { ...SPAN_ROW, id: SPAN_ID } },
      },
    };
  throw new Error(`Unexpected GET ${url}`);
};

let publish;
function Harness({ samplingPolicy = null }) {
  const { control } = useForm({
    defaultValues: {
      filters: [],
      startDate: null,
      endDate: null,
      rowType: "spans",
      evalsDetails: [],
      samplingPolicy,
    },
  });
  [, publish] = useSamplingPreview(control);
  return <TaskLivePreview control={control} projectId={PROJECT_ID} />;
}

const renderPreview = (props) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <Harness {...props} />
    </QueryClientProvider>,
  );

describe("Matching row: readable fields first, raw values behind Details", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockImplementation(read);
  });

  it("hides raw ids, the raw span name and the observation type until Details opens", async () => {
    const user = userEvent.setup();
    renderPreview();
    await screen.findByText("The reset link expired.");

    const details = screen.getByRole("button", { name: /Details/ });
    expect(details).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("faf1631e")).toBeNull();
    expect(screen.queryByText("e93b0dcc")).toBeNull();
    expect(screen.queryByText("support_agent")).toBeNull();
    expect(screen.queryByText("Observation type")).toBeNull();
    expect(screen.queryByText("Parent span")).toBeNull();
    // Readable fields stay in view.
    expect(screen.getByText("Input")).toBeInTheDocument();
    expect(screen.getByText("Output")).toBeInTheDocument();
    expect(screen.getByText("Support bot")).toBeInTheDocument();

    await user.click(details);
    expect(details).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByText("faf1631e").length).toBeGreaterThan(0);
    expect(screen.getAllByText("e93b0dcc").length).toBeGreaterThan(0);
    expect(screen.getByText("support_agent")).toBeInTheDocument();
    expect(screen.getByText("Observation type")).toBeInTheDocument();
  });

  it("opens Details when a search matches a hidden field", async () => {
    const user = userEvent.setup();
    renderPreview();
    await screen.findByText("The reset link expired.");
    await user.type(
      screen.getByPlaceholderText(/Search columns or values/),
      "observation",
    );
    expect(screen.getByRole("button", { name: /Details/ })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(screen.getByText("Observation type")).toBeInTheDocument();
  });

  it("never says evaluator mappings", async () => {
    const { container } = renderPreview();
    await screen.findByText("The reset link expired.");
    expect(container.textContent).not.toMatch(/evaluator mappings/i);
    expect(container.textContent).toMatch(/how fields feed each evaluation/);
  });
});

describe("Matching row header agrees with the sampling estimate", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockImplementation(read);
  });

  const policy = {
    ...defaultSamplingPolicy(),
    sampling_unit: "session",
    default: { target_n: 100 },
  };

  it("says Example matching row with no count before a preview runs", async () => {
    renderPreview({ samplingPolicy: policy });
    await screen.findByText("The reset link expired.");
    const workspace = screen.getByLabelText("Matching row workspace");
    expect(within(workspace).getByText("Example matching row")).toBeVisible();
    expect(workspace.textContent).not.toMatch(/at least/);
    expect(workspace.textContent).not.toMatch(/rows? match/);
  });

  it("shows the sample estimate separately from the example caption", async () => {
    renderPreview({ samplingPolicy: policy });
    await screen.findByText("The reset link expired.");
    act(() =>
      publish({
        scopeKey: "k",
        text: "3 conversations · 14 spans evaluated",
        compact: "3 conversations · 14 spans evaluated",
        rows: 14,
      }),
    );
    const workspace = screen.getByLabelText("Matching row workspace");
    const caption = within(workspace).getByText("Example matching row");
    const estimate = within(workspace).getByText(
      "Sample estimate: 3 conversations · 14 spans evaluated",
    );
    expect(caption.parentElement).not.toContainElement(estimate);
    expect(workspace.textContent).not.toMatch(/at least/);
    act(() => publish(null));
  });
});

describe("Phone status line does not repeat the Matching row pane", () => {
  const found = { previewStatus: "found", rowCount: 1, matchingTotal: 2 };
  it("does not repeat the example caption before a preview runs", () => {
    const text = narrowPreviewStatus("p1", found, { sampling: true });
    expect(text).toBe("");
  });

  it("does not repeat the estimate once the sample is previewed", () => {
    expect(
      narrowPreviewStatus("p1", found, {
        sampling: true,
        estimate: { compact: "3 conversations · 14 spans evaluated", rows: 14 },
      }),
    ).toBe("");
  });
});
