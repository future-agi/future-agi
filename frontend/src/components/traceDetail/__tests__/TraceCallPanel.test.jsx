import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  callDetail: vi.fn(),
  leftPanel: vi.fn(),
}));

vi.mock("src/sections/agents/helper", () => ({
  useVoiceCallDetail: (...args) => mocks.callDetail(...args),
}));
vi.mock("src/components/VoiceDetailDrawerV2/VoiceLeftPanel", () => ({
  default: (props) => {
    mocks.leftPanel(props);
    return <div data-testid="voice-left-panel" />;
  },
}));

import TraceCallPanel from "../TraceCallPanel";

const projectId = "10000000-0000-0000-0000-000000000001";
const renderPanel = (props) =>
  render(<TraceCallPanel traceId="trace-1" projectId={projectId} {...props} />);
// The props the Voice Observability panel received on its latest render.
const panelProps = () => mocks.leftPanel.mock.lastCall[0];
const returnDetail = (data) =>
  mocks.callDetail.mockReturnValue({ data, isFetching: false });

describe("TraceCallPanel", () => {
  beforeEach(() => {
    mocks.callDetail.mockReset();
    mocks.leftPanel.mockClear();
  });

  it("reads the Voice Observability call detail in the trace's project", () => {
    mocks.callDetail.mockReturnValue({ data: undefined, isFetching: true });
    renderPanel();

    expect(mocks.callDetail).toHaveBeenLastCalledWith("trace-1", {
      enabled: true,
      projectId,
    });
    expect(screen.queryByTestId("voice-left-panel")).toBeNull();
  });

  it("shows the call in the Voice Observability left panel", () => {
    const projection = { state: "rejected" };
    returnDetail({
      id: "trace-1",
      trace_id: "trace-1",
      transcript: [{ role: "user", content: "Hi" }],
      recording_attachment: projection,
    });
    renderPanel();

    expect(screen.getByTestId("voice-left-panel")).toBeInTheDocument();
    expect(panelProps().data).toMatchObject({
      trace_id: "trace-1",
      project_id: projectId,
      module: "project",
      transcript: [{ role: "user", content: "Hi" }],
    });
    // The detail's own projection is passed through untouched.
    expect(panelProps().data.recording_attachment).toBe(projection);
    // Round play button with the peaks waveform; a seek bar without peaks.
    expect(panelProps().recordingVariant).toBe("trace");
  });

  it("does not fall back to a legacy recording URL when the projection is missing", () => {
    returnDetail({
      trace_id: "trace-1",
      recording_url: "https://legacy.example/a",
    });
    renderPanel();

    const { data } = panelProps();
    expect(Object.hasOwn(data, "recording_attachment")).toBe(true);
    expect(data.recording_attachment).toBeNull();
  });

  it("adds the call's tool spans as activity that opens the span on the right", () => {
    const T0 = Date.parse("2026-11-24T10:00:00Z");
    const at = (offset) => new Date(T0 + offset).toISOString();
    const transcript = [
      { role: "user", content: "Where is it?", timestamp: at(500) },
      { role: "assistant", content: "Checking.", timestamp: at(2500) },
      { role: "assistant", content: "Shipped.", timestamp: at(4500) },
    ];
    const tool = {
      observation_span: {
        id: "tool-1",
        name: "lookup_order",
        observation_type: "tool",
        start_time: at(3000),
        end_time: at(4000),
        input: "private",
      },
      children: [],
    };
    const spans = [
      {
        observation_span: {
          id: "root-1",
          start_time: at(0),
          observation_type: "conversation",
        },
        children: [tool],
      },
    ];
    returnDetail({
      trace_id: "trace-1",
      transcript,
      observation_span: [{ id: "root-1" }],
    });
    const onSelectSpan = vi.fn();
    renderPanel({ spans, onSelectSpan });

    const props = panelProps();
    expect(props.onSelectActivity).toBe(onSelectSpan);
    expect(props.activity).toEqual([
      expect.objectContaining({
        spanId: "tool-1",
        name: "lookup_order",
        startMs: 3000,
        endMs: 4000,
        interleaved: true,
        anchorTurnId: "call-turn-2",
      }),
    ]);
    expect(props.data.transcript.map((turn) => turn.id)).toEqual([
      "call-turn-0",
      "call-turn-1",
      "call-turn-2",
    ]);
    // The fetched call detail itself is not modified.
    expect(transcript.every((turn) => !("id" in turn))).toBe(true);
    expect(JSON.stringify(props.activity)).not.toContain("private");
  });

  it("keeps the same transcript object when only the tree refreshes", () => {
    returnDetail({
      trace_id: "trace-1",
      transcript: [{ role: "user", content: "Hi" }],
      observation_span: [{ id: "root-1" }],
    });
    const freshTree = () => [
      {
        observation_span: {
          id: "root-1",
          start_time: "2026-11-24T10:00:00Z",
        },
        children: [],
      },
    ];
    const { rerender } = renderPanel({ spans: freshTree() });
    const before = panelProps().data.transcript;

    rerender(
      <TraceCallPanel
        traceId="trace-1"
        projectId={projectId}
        spans={freshTree()}
      />,
    );

    expect(panelProps().data.transcript).toBe(before);
  });

  it("has no activity without the drawer's tree", () => {
    returnDetail({
      trace_id: "trace-1",
      transcript: [],
      observation_span: [{ id: "root-1" }],
    });
    renderPanel();

    expect(panelProps().activity).toEqual([]);
  });

  it("says the call failed to load when the read errors", () => {
    mocks.callDetail.mockReturnValue({
      error: new Error("x"),
      isFetching: false,
    });
    renderPanel();

    expect(screen.getByText("Failed to load call")).toBeInTheDocument();
    expect(screen.queryByTestId("voice-left-panel")).toBeNull();
  });
});
