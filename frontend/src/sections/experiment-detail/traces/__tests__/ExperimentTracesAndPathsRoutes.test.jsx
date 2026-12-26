import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const queryState = vi.hoisted(() => ({ data: null }));
const expDetail = vi.hoisted(() => ({
  data: {
    dataset_id: "ds-1",
    runs: [{ run_id: "run-1" }, { run_id: "run-2" }],
  },
}));
const datasetRuns = vi.hoisted(() => ({
  data: { pinned_run_id: "run-1" },
}));
const pathsSpy = vi.hoisted(() => vi.fn());

vi.mock("@tanstack/react-query", () => ({
  useQuery: () => ({ data: queryState.data, isLoading: false, isError: false }),
  keepPreviousData: (d) => d,
}));
vi.mock("react-helmet-async", () => ({
  Helmet: () => null,
}));
vi.mock("react-router-dom", () => ({
  useParams: () => ({ experimentId: "exp-1" }),
  useSearchParams: () => [new URLSearchParams(""), vi.fn()],
}));
vi.mock("src/api/develop/runs", () => ({
  useExperimentDetail: () => ({ data: expDetail.data }),
  useDatasetRuns: () => ({ data: datasetRuns.data }),
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/utils/axios", () => ({ default: {}, endpoints: {} }));
vi.mock("src/sections/experiment-detail/paths/PathsView", () => ({
  default: (props) => {
    pathsSpy(props);
    return <div data-testid="paths-view-mounted">{props.experimentId}</div>;
  },
}));

import TracesView from "../TracesView";
import { runTracesView } from "../tracesModel";
import ExperimentPaths from "src/pages/dashboard/Develop/ExperimentPaths";

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));

afterEach(() => {
  cleanup();
  pathsSpy.mockClear();
});

describe("V2 Experiment Traces and Paths routes and unrecorded-trace honesty", () => {
  it("mounts paths and traces child routes under experiment/:experimentId in dashboard.jsx", () => {
    const dashboardPath = path.resolve(
      THIS_DIR,
      "../../../../routes/sections/dashboard.jsx",
    );
    const source = readFileSync(dashboardPath, "utf8");
    const blockStart = source.indexOf('path: "experiment/:experimentId"');
    const blockEnd = source.indexOf(
      'path: "individual-experiment/:individualExperimentId"',
      blockStart,
    );
    expect(blockStart).toBeGreaterThan(-1);
    expect(blockEnd).toBeGreaterThan(blockStart);
    const expRoutes = source.slice(blockStart, blockEnd);
    expect(expRoutes).toContain('path: "paths"');
    expect(expRoutes).toContain("<ExperimentPaths />");
    expect(expRoutes).toContain('path: "traces"');
    expect(expRoutes).toContain("<ExperimentTraces />");
  });

  it("ExperimentPaths passes experiment datasetId, runIds, and baselineId to PathsView", () => {
    render(<ExperimentPaths />);
    expect(screen.getByTestId("paths-view-mounted")).toHaveTextContent("exp-1");
    expect(pathsSpy).toHaveBeenCalledWith({
      datasetId: "ds-1",
      experimentId: "exp-1",
      runIds: ["run-1", "run-2"],
      baselineId: "run-1",
    });
  });

  it("runTracesView preserves items_with_trace and not_joined metadata", () => {
    const emptyUnrecorded = runTracesView({
      traces: [],
      items_with_trace: 0,
      not_joined: [],
      offset: 0,
      has_more: false,
    });
    expect(emptyUnrecorded.items_with_trace).toBe(0);
    expect(emptyUnrecorded.not_joined).toEqual([]);

    const unjoined = runTracesView({
      traces: [],
      items_with_trace: 2,
      not_joined: [{ trace_id: "t1", reason: "not_in_span_store" }],
      offset: 0,
      has_more: false,
    });
    expect(unjoined.items_with_trace).toBe(2);
    expect(unjoined.not_joined).toHaveLength(1);
  });

  it("TracesView explains when no traces were recorded vs when traces could not be joined", () => {
    queryState.data = {
      count: 0,
      summary: { traces: 0, errors: 0 },
      results: [],
      failed_evals: [],
      items_with_trace: 0,
      not_joined: [],
    };
    const { rerender } = render(
      <TracesView experimentId="exp-1" runId="run-1" />,
    );
    expect(screen.getByTestId("run-traces-empty")).toHaveTextContent(
      /No traces were recorded for this run/i,
    );

    queryState.data = {
      count: 0,
      summary: { traces: 0, errors: 0 },
      results: [],
      failed_evals: [],
      items_with_trace: 2,
      not_joined: [
        { trace_id: "t1", reason: "not_in_span_store" },
        { trace_id: "t2", reason: "not_in_span_store" },
      ],
    };
    rerender(<TracesView experimentId="exp-1" runId="run-1" />);
    expect(screen.getByTestId("run-traces-empty")).toHaveTextContent(
      /2 could not be joined to span data/i,
    );
  });
});
