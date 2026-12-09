import React from "react";
import { fireEvent, render, renderHook, screen } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { graphOfTree } from "src/sections/common/Trajectory/flowGraph";
import { flattenSpans } from "src/sections/common/Trajectory/graphNodes";
import { spanIdsByStep } from "src/sections/common/Trajectory/trajectoryMarkers";
import LaneTimelines from "../LaneTimelines";
import { evidenceId, inspectionOf } from "../laneEvidence";
import useLaneGraphs from "../useLaneGraphs";

const { detail, inspect } = vi.hoisted(() => ({
  detail: vi.fn(),
  inspect: vi.fn(),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: detail,
}));
vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/components/traceDetail/SpanTreeTimeline", () => ({
  default: ({ spans, onSelectSpan }) => (
    <div>
      {flattenSpans(spans).map(({ span }) => (
        <button key={span.id} onClick={() => onSelectSpan(span.id)}>
          {span.name}
        </button>
      ))}
    </div>
  ),
}));
vi.mock("src/components/traceDetail/SpanDetailPane", () => ({
  default: (props) => {
    inspect(props);
    return <div data-testid="inspected-span">{props.entry.observation_span.output}</div>;
  },
}));

const span = (trace, name, start, output) => ({
  id: "shared-id",
  trace_id: trace,
  parent_span_id: "root",
  name,
  observation_type: "tool",
  start_time: start,
  latency_ms: 10,
  output,
});
const first = span("trace-a", "early", "2026-01-01T00:00:00Z", "first output");
const later = span("trace-b", "later", "2026-01-01T00:00:01Z", "later output");
const outsider = { ...later, id: "outside", name: "nonmember" };
const trial = {
  trace_id: "trace-a",
  trace_ids: ["trace-a", "trace-b"],
  project_id: "project-a",
  // Even a span not referenced by Steps cannot enter a comparison graph.
  trace_spans: [first, later, outsider],
  steps: [
    { n: 1, id: first.id, trace_id: first.trace_id, type: "tool", name: first.name },
    { n: 2, id: later.id, trace_id: later.trace_id, type: "tool", name: later.name },
  ],
};

describe("shared session evidence", () => {
  beforeEach(() => {
    inspect.mockReset();
    detail.mockReset();
    detail.mockReturnValue({ data: null, isLoading: false });
  });

  it("uses every trace with one step map and never fetches whole traces", () => {
    const lanes = [{
      id: "session:example", label: "Production", kind: "production",
      trial, steps: trial.steps, checks: [],
    }];
    const { result } = renderHook(() =>
      useLaneGraphs({ datasetId: "dataset", lanes, names: new Map() }),
    );
    expect(detail.mock.calls.map(([id]) => id)).toEqual([null, null, null, null]);
    const tree = result.current.graphs[0].tree;
    const ids = spanIdsByStep(tree);
    expect(ids).toEqual({
      1: evidenceId("trace-a", "shared-id"),
      2: evidenceId("trace-b", "shared-id"),
    });
    const graph = graphOfTree(tree);
    expect(graph.nodeToSpanIds).toEqual({ early: [ids[1]], later: [ids[2]] });
    expect(inspectionOf(tree, ids[2]).entry.observation_span).toMatchObject({
      id: "shared-id", trace_id: "trace-b", output: "later output",
    });
    render(<LaneTimelines graphs={result.current.graphs} />);
    expect(screen.queryByText("nonmember")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "later" }));
    expect(screen.getByTestId("inspected-span").textContent).toBe("later output");
    const props = inspect.mock.calls.at(-1)[0];
    expect(props.entry.observation_span.id).toBe("shared-id");
    expect(props.entry.observation_span.trace_id).toBe("trace-b");
    expect(props.entry.observation_span.trace).toBe("trace-b");
    expect(props.projectId).toBe("project-a");
    expect(flattenSpans(props.allSpans).map(({ span: s }) => s.trace_id)).toEqual([
      "trace-b",
    ]);
  });

  it("keeps timeline selection scoped when lanes have equal span identities", () => {
    const lanes = ["project-a", "project-b"].map((project, i) => ({
      id: `session:${i}`, label: `Production ${i}`, kind: "production",
      trial: {
        ...trial, project_id: project,
        trace_spans: [{ ...first, output: `output ${i}` }],
        steps: [trial.steps[0]],
      },
      steps: [trial.steps[0]], checks: [],
    }));
    const { result } = renderHook(() =>
      useLaneGraphs({ datasetId: "dataset", lanes, names: new Map() }),
    );
    render(<LaneTimelines graphs={result.current.graphs} />);
    fireEvent.click(screen.getAllByRole("button", { name: "early" })[1]);
    expect(screen.getByTestId("inspected-span").textContent).toBe("output 1");
  });
});
