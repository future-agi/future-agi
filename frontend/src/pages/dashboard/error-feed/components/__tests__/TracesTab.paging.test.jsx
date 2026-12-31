/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import TracesTab from "../TracesTab";

const mocks = vi.hoisted(() => ({
  response: { traces: [], total: 0 },
  useErrorFeedTraces: vi.fn(),
  drawerProps: vi.fn(),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedTraces: mocks.useErrorFeedTraces,
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: { source: "prototype" } }),
}));
vi.mock("src/sections/agents/helper", () => ({
  useVoiceCallDetail: () => ({ data: undefined, isFetching: false }),
}));
vi.mock("src/components/VoiceDetailDrawerV2/VoiceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: (props) => {
    mocks.drawerProps(props);
    return null;
  },
}));

const AGG = {
  total_traces: 230,
  avg_score: null,
  avg_turns: null,
  p50_latency: 0,
  p95_latency: 0,
};

const pageOf = (traces, total) => ({ traces, total, aggregates: AGG });

const error = { cluster_id: "E-1", project_id: "project-1" };
const lastParams = () => mocks.useErrorFeedTraces.mock.lastCall[1];
const searchBox = () =>
  screen.getByPlaceholderText("Search traces or conversations");

describe("TracesTab server paging and search", () => {
  beforeEach(() => {
    mocks.response = pageOf([], 0);
    mocks.useErrorFeedTraces.mockReset();
    mocks.useErrorFeedTraces.mockImplementation(() => ({
      data: mocks.response,
      isLoading: false,
    }));
    mocks.drawerProps.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("asks for the first page of 50 with no search", () => {
    render(<TracesTab error={error} />);

    const [clusterId, params] = mocks.useErrorFeedTraces.mock.calls[0];
    expect(clusterId).toBe("E-1");
    expect(params).toEqual({ limit: 50, offset: 0 });
  });

  it("pages through the API total and asks for the next offset", () => {
    mocks.response = pageOf([{ id: "trace-1", input: "hello" }], 230);

    render(<TracesTab error={error} />);

    expect(screen.getByText("1–50 of 230")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Next page"));
    expect(lastParams()).toEqual({ limit: 50, offset: 50 });
    expect(screen.getByText("51–100 of 230")).toBeInTheDocument();
  });

  it("sends the debounced search from the first page", () => {
    vi.useFakeTimers();
    mocks.response = pageOf([{ id: "trace-1", input: "hello" }], 230);

    render(<TracesTab error={error} />);
    fireEvent.click(screen.getByLabelText("Next page"));
    expect(lastParams()).toEqual({ limit: 50, offset: 50 });

    fireEvent.change(searchBox(), { target: { value: "  refund " } });
    expect(lastParams()).toEqual({ limit: 50, offset: 0 });

    act(() => {
      vi.advanceTimersByTime(400);
    });
    expect(lastParams()).toEqual({ limit: 50, offset: 0, search: "refund" });
  });

  it("renders the server's matches as returned with the match total", () => {
    vi.useFakeTimers();
    mocks.response = pageOf(
      [
        { id: "trace-1", input: "no hit in this text" },
        { id: "trace-2", input: "nor here" },
      ],
      7,
    );

    render(<TracesTab error={error} />);
    fireEvent.change(searchBox(), { target: { value: "refund" } });
    act(() => {
      vi.advanceTimersByTime(400);
    });

    expect(screen.getByText("no hit in this text")).toBeInTheDocument();
    expect(screen.getByText("nor here")).toBeInTheDocument();
    expect(screen.getByText("7 matching traces")).toBeInTheDocument();
    expect(screen.getByText("1–7 of 7")).toBeInTheDocument();
  });

  it("shows a search total the server did not finish counting as a lower bound", () => {
    vi.useFakeTimers();
    mocks.response = {
      ...pageOf([{ id: "trace-1", input: "a refund" }], 200),
      total_exact: false,
    };

    render(<TracesTab error={error} />);
    fireEvent.change(searchBox(), { target: { value: "refund" } });
    act(() => {
      vi.advanceTimersByTime(400);
    });

    expect(screen.getByText("200+ matching traces")).toBeInTheDocument();
    expect(screen.getByText("1–50 of 200+")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Next page"));
    expect(lastParams()).toEqual({ limit: 50, offset: 50, search: "refund" });
  });

  it("keeps the pager on an empty page", () => {
    mocks.response = pageOf([], 120);

    render(<TracesTab error={error} />);

    expect(screen.getByText("No linked traces yet")).toBeInTheDocument();
    expect(screen.getByLabelText("Previous page")).toBeInTheDocument();
    expect(screen.getByText("1–50 of 120")).toBeInTheDocument();
  });

  it("freezes the pager while the next page loads", () => {
    mocks.response = pageOf([{ id: "trace-1", input: "hello" }], 230);
    mocks.useErrorFeedTraces.mockImplementation(() => ({
      data: mocks.response,
      isLoading: false,
      isPlaceholderData: true,
    }));

    render(<TracesTab error={error} />);

    expect(screen.getByText("Loading page…")).toBeInTheDocument();
    expect(screen.getByLabelText("Next page")).toBeDisabled();
    expect(screen.getByLabelText("Previous page")).toBeDisabled();
  });

  it("starts a new issue on its first page with no search", () => {
    vi.useFakeTimers();
    mocks.response = pageOf([{ id: "trace-1", input: "hello" }], 230);

    const { rerender } = render(<TracesTab key="E-1" error={error} />);
    fireEvent.click(screen.getByLabelText("Next page"));
    fireEvent.change(searchBox(), { target: { value: "refund" } });
    act(() => {
      vi.advanceTimersByTime(400);
    });
    fireEvent.click(screen.getByLabelText("Next page"));
    expect(lastParams()).toEqual({ limit: 50, offset: 50, search: "refund" });

    const other = { cluster_id: "E-2", project_id: "project-1" };
    rerender(<TracesTab key="E-2" error={other} />);

    const firstForOther = mocks.useErrorFeedTraces.mock.calls.find(
      ([clusterId]) => clusterId === "E-2",
    );
    expect(firstForOther[1]).toEqual({ limit: 50, offset: 0 });
    expect(searchBox()).toHaveValue("");
  });

  it("stops drawer next on the last row of the page", () => {
    mocks.response = pageOf(
      [
        { id: "trace-1", input: "first" },
        { id: "trace-2", input: "second" },
      ],
      230,
    );

    render(<TracesTab error={error} />);
    fireEvent.click(screen.getByText("second").closest("tr"));

    expect(mocks.drawerProps.mock.lastCall[0]).toMatchObject({
      traceId: "trace-2",
      hasPrev: true,
      hasNext: false,
    });
  });
});
