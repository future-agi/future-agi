import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SessionHistory from "./SessionHistory";

vi.mock("../SessionsView/Conversation", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ human, ai }) => (
    <div data-testid="conversation">
      {human}|{ai}
    </div>
  ),
}));

vi.mock("../SessionsView/TraceCardRightSection", () => ({
  default: () => <div />,
}));

const CHIP = "content-unavailable-chip";

const PREVIEW_TRACE = Object.freeze({
  trace_id: "trace-preview",
  input: "[input preview]",
  output: "the full output",
  system_metrics: {},
  evals_metrics: {},
  content_unavailable: Object.freeze(["input"]),
});

const FULL_TRACE = Object.freeze({
  trace_id: "trace-full",
  input: "the full input",
  output: "another full output",
  system_metrics: {},
  evals_metrics: {},
});

const renderHistory = (traceDetail) =>
  render(
    <SessionHistory
      traceDetail={traceDetail}
      loading={false}
      isFetchingNextPage={false}
    />,
  );

describe("SessionHistory with unavailable trace content", () => {
  it("marks only the trace whose input/output is the stored preview", () => {
    renderHistory([PREVIEW_TRACE, FULL_TRACE]);

    const conversations = screen.getAllByTestId("conversation");
    expect(conversations).toHaveLength(2);
    expect(conversations[0]).toHaveTextContent(
      "[input preview]|the full output",
    );
    expect(conversations[1]).toHaveTextContent(
      "the full input|another full output",
    );
    expect(screen.getAllByTestId(CHIP)).toHaveLength(1);
    expect(
      screen.getByText("Full content unavailable — preview shown"),
    ).toBeInTheDocument();
  });

  it("renders a single chip when both sides of a trace are previews", () => {
    const bothSides = Object.freeze({
      ...PREVIEW_TRACE,
      trace_id: "trace-both",
      output: "[output preview]",
      content_unavailable: Object.freeze(["input", "output"]),
    });
    renderHistory([bothSides]);

    expect(screen.getAllByTestId("conversation")).toHaveLength(1);
    expect(screen.getAllByTestId(CHIP)).toHaveLength(1);
  });

  it("renders no chip when every trace has full content", () => {
    renderHistory([FULL_TRACE]);

    expect(screen.getAllByTestId("conversation")).toHaveLength(1);
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });
});
