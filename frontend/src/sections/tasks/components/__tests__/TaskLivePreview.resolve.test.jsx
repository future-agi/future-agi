import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import { render, screen, waitFor, within } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  readQuery: mocks.get,
  default: { get: mocks.get },
  endpoints: {
    project: {
      getCallLogs: "/calls/",
      getTracesForObserveProject: () => "/traces/",
      getSpansForObserveProject: () => "/spans/",
      projectSessionList: () => "/sessions/",
      getTrace: (id) => `/traces/${id}/`,
      getObservationSpan: (id) => `/span-details/${id}/`,
      getVoiceCallDetail: "/calls/detail/",
      traceSession: "/sessions/",
      projectExperimentDetail: (id) => `/projects/${id}/`,
    },
  },
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/SpanRowList", () => ({
  default: () => null,
}));
vi.mock("src/components/inline-audio/inline-row-audio", () => ({
  InlineAudio: () => null,
  RecordingGroup: () => null,
}));

import TaskLivePreview from "../TaskLivePreview";

const PROJECT_ID = "00000000-0000-4000-8000-000000000111";

const page = (table) => ({
  data: {
    status: true,
    result: {
      config: [],
      table,
      metadata: {
        total_rows: table.length,
        total_rows_is_lower_bound: false,
        has_more: false,
        next_cursor: null,
      },
    },
  },
});

const SPAN_ROW = {
  span_id: "span-1",
  trace_id: "trace-1",
  project_id: PROJECT_ID,
  start_time: "2026-09-01T12:01:02.123456Z",
  observation_type: "SPAN",
  service_name: "test-service",
  _version: "1",
};

function Harness({ onTestStateChange, noProject, noProjects }) {
  const { control } = useForm({
    defaultValues: {
      filters: [],
      startDate: null,
      endDate: null,
      evalsDetails: [],
      rowType: "spans",
      runType: "historical",
    },
  });
  return (
    <TaskLivePreview
      control={control}
      projectId={noProject ? "" : PROJECT_ID}
      noProjects={noProjects}
      onTestStateChange={onTestStateChange}
    />
  );
}
Harness.propTypes = {
  onTestStateChange: PropTypes.func.isRequired,
  noProject: PropTypes.bool,
  noProjects: PropTypes.bool,
};

const renderPreview = (props = {}) => {
  const onTestStateChange = vi.fn();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <Harness onTestStateChange={onTestStateChange} {...props} />
    </QueryClientProvider>,
  );
  return { onTestStateChange };
};

const lastState = (fn) => fn.mock.calls[fn.mock.calls.length - 1]?.[0];

describe("the Matching row preview always resolves", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("names what it is doing while the read is out, with no bare spinner", async () => {
    mocks.get.mockImplementation(() => new Promise(() => {}));
    const { onTestStateChange } = renderPreview();

    const pane = screen.getByLabelText("Matching row workspace");
    expect(
      await within(pane).findByText("Finding a matching row…"),
    ).toBeVisible();
    expect(within(pane).queryByRole("progressbar")).not.toBeInTheDocument();
    await waitFor(() =>
      expect(lastState(onTestStateChange)).toEqual(
        expect.objectContaining({ previewStatus: "loading" }),
      ),
    );
  });

  it("ends in an error with Try again when the read takes longer than 15 s", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocks.get.mockImplementation(() => new Promise(() => {}));
    const { onTestStateChange } = renderPreview();

    await screen.findByText("Finding a matching row…");
    await act(async () => {
      vi.advanceTimersByTime(14000);
    });
    expect(screen.getByText("Finding a matching row…")).toBeVisible();
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });

    expect(
      screen.queryByText("Finding a matching row…"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("Finding a row is taking longer than it should."),
    ).toBeVisible();
    expect(lastState(onTestStateChange)).toEqual(
      expect.objectContaining({ previewStatus: "error" }),
    );

    // Try again goes back to the labelled loading state and asks again.
    const callsBefore = mocks.get.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Finding a matching row…")).toBeVisible();
    await waitFor(() =>
      expect(mocks.get.mock.calls.length).toBeGreaterThan(callsBefore),
    );
  });

  it("ends in a row, reporting how many were found", async () => {
    mocks.get.mockImplementation(async (url) => {
      if (url === "/spans/") return page([SPAN_ROW]);
      throw new Error(`Not needed by this test: ${url}`);
    });
    const { onTestStateChange } = renderPreview();

    await waitFor(() =>
      expect(lastState(onTestStateChange)).toEqual(
        expect.objectContaining({ previewStatus: "found", rowCount: 1 }),
      ),
    );
    expect(
      screen.queryByText("Finding a matching row…"),
    ).not.toBeInTheDocument();
  });

  it("ends in an explicit empty state for a window with no rows", async () => {
    mocks.get.mockResolvedValue(page([]));
    const { onTestStateChange } = renderPreview();

    expect(
      await screen.findByText("No matching rows in this window yet"),
    ).toBeVisible();
    expect(
      screen.queryByText("Finding a matching row…"),
    ).not.toBeInTheDocument();
    await waitFor(() =>
      expect(lastState(onTestStateChange)).toEqual(
        expect.objectContaining({ previewStatus: "empty", rowCount: 0 }),
      ),
    );
  });

  it("ends in an error when the read fails", async () => {
    mocks.get.mockRejectedValue(new Error("Network Error"));
    const { onTestStateChange } = renderPreview();

    await waitFor(() =>
      expect(lastState(onTestStateChange)).toEqual(
        expect.objectContaining({ previewStatus: "error" }),
      ),
    );
    expect(
      screen.queryByText("Finding a matching row…"),
    ).not.toBeInTheDocument();
  });
});

describe("the preview when there is no project to pick", () => {
  it("offers Set up Observe instead of asking to pick a project", () => {
    renderPreview({ noProject: true, noProjects: true });
    const pane = screen.getByLabelText("Matching row workspace");
    expect(
      within(pane).getByRole("link", { name: "Set up Observe" }),
    ).toHaveAttribute("href", "/dashboard/observe");
    expect(
      within(pane).queryByText("Pick a project to preview one"),
    ).not.toBeInTheDocument();
  });

  it("still asks to pick a project when projects exist", () => {
    renderPreview({ noProject: true, noProjects: false });
    const pane = screen.getByLabelText("Matching row workspace");
    expect(
      within(pane).getByText("Pick a project to preview one"),
    ).toBeVisible();
    expect(
      within(pane).queryByRole("link", { name: "Set up Observe" }),
    ).not.toBeInTheDocument();
  });
});
