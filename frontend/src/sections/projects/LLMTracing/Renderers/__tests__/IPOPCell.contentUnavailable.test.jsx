import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { CONTENT_UNAVAILABLE_VALUE } from "src/components/traceDetailDrawer/contentUnavailable";
import IPOPCell from "../IPOPCell";
import IPOPTooltipComponent from "../IPOPTooltipComponent";

// The trace and span lists mark a row whose input or output is only the
// stored preview with `content_unavailable`. The input/output cell and its
// hover tooltip must show the marker for that side, never the preview.
const colDefFor = (id) => ({ field: id, context: { sourceColumn: { id } } });

const row = Object.freeze({
  trace_id: "t-1",
  input: "[preview] the first 200 characters",
  output: "the full output",
  content_unavailable: ["input"],
});

const jsonPreview = JSON.stringify({ messages: [{ content: "[preview] hi" }] });

describe("IPOPCell content_unavailable marker", () => {
  it("shows the marker and not the preview for a listed side", () => {
    render(
      <IPOPCell value={row.input} data={row} colDef={colDefFor("input")} />,
    );
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(screen.queryByText(/\[preview\]/)).toBeNull();
  });

  it("hides a JSON preview of a listed side too", () => {
    render(
      <IPOPCell
        value={jsonPreview}
        data={{ ...row, input: jsonPreview }}
        colDef={colDefFor("input")}
      />,
    );
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(screen.queryByText(/\[preview\]/)).toBeNull();
    expect(screen.queryByText(/messages/)).toBeNull();
  });

  it("marks a listed side even when its preview is empty", () => {
    render(<IPOPCell value={null} data={row} colDef={colDefFor("input")} />);
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(screen.queryByText("-")).toBeNull();
  });

  it("leaves the other side of the same row unchanged", () => {
    render(
      <IPOPCell value={row.output} data={row} colDef={colDefFor("output")} />,
    );
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
    expect(screen.getByText("the full output")).toBeInTheDocument();
  });

  it("leaves rows without the marker unchanged", () => {
    const inline = { trace_id: "t-2", input: "hello" };
    render(
      <IPOPCell value="hello" data={inline} colDef={colDefFor("input")} />,
    );
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
    expect(screen.getByText("hello")).toBeInTheDocument();
  });

  it("ignores sides the UI does not know", () => {
    const odd = {
      trace_id: "t-3",
      input: "hello",
      content_unavailable: ["metadata"],
    };
    render(<IPOPCell value="hello" data={odd} colDef={colDefFor("input")} />);
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
    expect(screen.getByText("hello")).toBeInTheDocument();
  });

  it("re-renders a recycled cell whose marker changed but value did not", () => {
    const inline = { trace_id: "t-4", input: row.input };
    const { rerender } = render(
      <IPOPCell value={row.input} data={inline} colDef={colDefFor("input")} />,
    );
    expect(screen.getByText(row.input)).toBeInTheDocument();
    rerender(
      <IPOPCell value={row.input} data={row} colDef={colDefFor("input")} />,
    );
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(screen.queryByText(/\[preview\]/)).toBeNull();
  });
});

describe("IPOPTooltipComponent content_unavailable marker", () => {
  it("shows the marker and not the preview for a listed side", () => {
    render(
      <IPOPTooltipComponent
        value={row.input}
        data={row}
        colDef={colDefFor("input")}
      />,
    );
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(screen.queryByText(/\[preview\]/)).toBeNull();
  });

  it("hides a parsed JSON preview of a listed side too", () => {
    render(
      <IPOPTooltipComponent
        value={JSON.parse(jsonPreview)}
        data={{ ...row, input: jsonPreview }}
        colDef={colDefFor("input")}
      />,
    );
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(screen.queryByText(/\[preview\]/)).toBeNull();
  });

  it("leaves the other side of the same row unchanged", () => {
    render(
      <IPOPTooltipComponent
        value={row.output}
        data={row}
        colDef={colDefFor("output")}
      />,
    );
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
    expect(screen.getByText("the full output")).toBeInTheDocument();
  });

  it("leaves rows without the marker unchanged", () => {
    render(
      <IPOPTooltipComponent
        value="hello"
        data={{ trace_id: "t-2", input: "hello" }}
        colDef={colDefFor("input")}
      />,
    );
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
    expect(screen.getByText("hello")).toBeInTheDocument();
  });
});

// The cell and the tooltip hide the preview, so their chip must not say a
// preview is shown.
describe("IPOPCell and IPOPTooltipComponent chip wording", () => {
  it("labels the cell's chip without a preview", () => {
    render(
      <IPOPCell value={row.input} data={row} colDef={colDefFor("input")} />,
    );
    expect(screen.getByText(CONTENT_UNAVAILABLE_VALUE)).toBeInTheDocument();
    expect(screen.queryByText(/preview shown/)).toBeNull();
  });

  it("gives the cell's chip a title without the preview sentence", async () => {
    render(
      <IPOPCell
        value={row.input}
        data={row}
        colDef={colDefFor("input")}
        subject="trace"
      />,
    );
    fireEvent.mouseOver(screen.getByTestId("content-unavailable-chip"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "The full input of this trace could not be loaded.",
    );
    expect(tooltip).not.toHaveTextContent(/shortened preview/);
  });

  it("labels the tooltip's chip without a preview", () => {
    render(
      <IPOPTooltipComponent
        value={CONTENT_UNAVAILABLE_VALUE}
        data={row}
        colDef={colDefFor("input")}
      />,
    );
    expect(screen.getByText(CONTENT_UNAVAILABLE_VALUE)).toBeInTheDocument();
    expect(screen.queryByText(/preview shown/)).toBeNull();
  });
});
