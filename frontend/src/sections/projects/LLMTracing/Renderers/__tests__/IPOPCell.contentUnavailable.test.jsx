import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import IPOPCell from "../IPOPCell";
import IPOPTooltipComponent from "../IPOPTooltipComponent";
import { getTraceListColumnDefs } from "../../common";
import { CONTENT_UNAVAILABLE_VALUE } from "src/components/traceDetailDrawer/contentUnavailable";

vi.mock("src/components/iconify", () => ({ default: () => <span /> }));

const CHIP = "content-unavailable-chip";

// A row whose full input could not be read: `input` holds only the stored
// preview and the backend lists the side in `content_unavailable`.
const PREVIEW = "[preview] the first 200 characters";
const ROW = Object.freeze({
  input: PREVIEW,
  output: "the full output",
  content_unavailable: Object.freeze(["input"]),
});
const UNMARKED = Object.freeze({ input: PREVIEW, output: "the full output" });
const JSON_PREVIEW_OBJECT = {
  messages: [{ role: "user", content: "json preview token" }],
};
const JSON_PREVIEW = JSON.stringify(JSON_PREVIEW_OBJECT);

// Real column defs, so colDef.context.sourceColumn.id is set as in the grid.
const colDefFor = (id) =>
  getTraceListColumnDefs({ id, name: id, isVisible: true });
const INPUT = colDefFor("input");
const OUTPUT = colDefFor("output");

describe("IPOPCell content_unavailable marker", () => {
  it("shows the marker, not the preview, for a listed side", () => {
    const { container } = render(
      <IPOPCell value={PREVIEW} data={ROW} colDef={INPUT} />,
    );
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(screen.getByText("Full content unavailable")).toBeInTheDocument();
    expect(screen.queryByText(PREVIEW)).toBeNull();
    expect(container.textContent).not.toContain("[preview]");
  });

  it("hides a JSON preview too", () => {
    const { container } = render(
      <IPOPCell
        value={JSON_PREVIEW}
        data={{ ...ROW, input: JSON_PREVIEW }}
        colDef={INPUT}
      />,
    );
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(container.textContent).not.toContain("json preview token");
  });

  it("hides an object preview too", () => {
    const { container } = render(
      <IPOPCell
        value={JSON_PREVIEW_OBJECT}
        data={{ ...ROW, input: JSON_PREVIEW_OBJECT }}
        colDef={INPUT}
      />,
    );
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(container.textContent).not.toContain("json preview token");
  });

  it.each(["", null])(
    "shows the marker, not '-', for an empty listed preview (%j)",
    (empty) => {
      render(
        <IPOPCell value={empty} data={{ ...ROW, input: empty }} colDef={INPUT} />,
      );
      expect(screen.getByTestId(CHIP)).toBeInTheDocument();
      expect(screen.queryByText("-")).toBeNull();
    },
  );

  it("leaves the other side of the same row unchanged", () => {
    render(<IPOPCell value="the full output" data={ROW} colDef={OUTPUT} />);
    expect(screen.getByText("the full output")).toBeInTheDocument();
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });

  it("leaves a row without the marker unchanged", () => {
    render(<IPOPCell value={PREVIEW} data={UNMARKED} colDef={INPUT} />);
    expect(screen.getByText(PREVIEW)).toBeInTheDocument();
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });

  it("still renders a JSON value on a row without the marker", () => {
    const { container } = render(
      <IPOPCell
        value={JSON_PREVIEW}
        data={{ input: JSON_PREVIEW }}
        colDef={INPUT}
      />,
    );
    expect(container.textContent).toContain("json preview token");
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });

  it("still shows '-' for an empty value on a row without the marker", () => {
    render(<IPOPCell value={null} data={{ input: null }} colDef={INPUT} />);
    expect(screen.getByText("-")).toBeInTheDocument();
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });

  it("ignores unknown sides in content_unavailable", () => {
    render(
      <IPOPCell
        value={PREVIEW}
        data={{ ...UNMARKED, content_unavailable: ["foo"] }}
        colDef={INPUT}
      />,
    );
    expect(screen.getByText(PREVIEW)).toBeInTheDocument();
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });

  it("re-renders a recycled cell whose marker changed but whose value did not", () => {
    const { rerender } = render(
      <IPOPCell value={PREVIEW} data={UNMARKED} colDef={INPUT} />,
    );
    expect(screen.getByText(PREVIEW)).toBeInTheDocument();
    expect(screen.queryByTestId(CHIP)).toBeNull();

    rerender(<IPOPCell value={PREVIEW} data={ROW} colDef={INPUT} />);
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(screen.queryByText(PREVIEW)).toBeNull();

    rerender(<IPOPCell value={PREVIEW} data={UNMARKED} colDef={INPUT} />);
    expect(screen.getByText(PREVIEW)).toBeInTheDocument();
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });

  it("re-renders when only the subject changes", async () => {
    const { rerender } = render(
      <IPOPCell value={PREVIEW} data={ROW} colDef={INPUT} />,
    );
    rerender(
      <IPOPCell value={PREVIEW} data={ROW} colDef={INPUT} subject="trace" />,
    );
    fireEvent.mouseOver(screen.getByTestId(CHIP));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "The full input of this trace could not be loaded.",
    );
  });
});

describe("IPOPTooltipComponent content_unavailable marker", () => {
  it("shows the marker, not the preview, for a listed side", () => {
    const { container } = render(
      <IPOPTooltipComponent value={PREVIEW} data={ROW} colDef={INPUT} />,
    );
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(screen.getByText(CONTENT_UNAVAILABLE_VALUE)).toBeInTheDocument();
    expect(container.textContent).not.toContain("[preview]");
  });

  it("shows the marker once when handed the marker value", () => {
    render(
      <IPOPTooltipComponent
        value={CONTENT_UNAVAILABLE_VALUE}
        data={ROW}
        colDef={INPUT}
      />,
    );
    expect(screen.getAllByText(CONTENT_UNAVAILABLE_VALUE)).toHaveLength(1);
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
  });

  it("hides a parsed JSON object preview", () => {
    const { container } = render(
      <IPOPTooltipComponent
        value={JSON_PREVIEW_OBJECT}
        data={{ ...ROW, input: JSON_PREVIEW_OBJECT }}
        colDef={INPUT}
      />,
    );
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(container.textContent).not.toContain("json preview token");
  });

  it("leaves the other side of the same row unchanged", () => {
    render(
      <IPOPTooltipComponent
        value="the full output"
        data={ROW}
        colDef={OUTPUT}
      />,
    );
    expect(screen.getByText("the full output")).toBeInTheDocument();
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });

  it("leaves a row without the marker unchanged", () => {
    render(
      <IPOPTooltipComponent value={PREVIEW} data={UNMARKED} colDef={INPUT} />,
    );
    expect(screen.getByText(PREVIEW)).toBeInTheDocument();
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });
});

describe("content_unavailable chip wording in list cells", () => {
  it("labels the cell chip without saying a preview is shown", async () => {
    render(
      <IPOPCell value={PREVIEW} data={ROW} colDef={INPUT} subject="trace" />,
    );
    const chip = screen.getByTestId(CHIP);
    expect(chip).toHaveTextContent(CONTENT_UNAVAILABLE_VALUE);
    expect(screen.queryByText(/preview shown/)).toBeNull();

    fireEvent.mouseOver(chip);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "The full input of this trace could not be loaded.",
    );
    expect(tooltip).not.toHaveTextContent(/shortened preview/);
  });

  it("names the output side", async () => {
    render(
      <IPOPCell
        value="the full output"
        data={{ ...UNMARKED, content_unavailable: ["output"] }}
        colDef={OUTPUT}
        subject="trace"
      />,
    );
    fireEvent.mouseOver(screen.getByTestId(CHIP));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "The full output of this trace could not be loaded.",
    );
  });

  it("says span when no subject is passed", async () => {
    render(<IPOPCell value={PREVIEW} data={ROW} colDef={INPUT} />);
    fireEvent.mouseOver(screen.getByTestId(CHIP));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "The full input of this span could not be loaded.",
    );
    expect(tooltip).not.toHaveTextContent(/shortened preview/);
  });

  it("labels the tooltip component's chip without saying a preview is shown", async () => {
    render(
      <IPOPTooltipComponent
        value={CONTENT_UNAVAILABLE_VALUE}
        data={ROW}
        colDef={INPUT}
        subject="trace"
      />,
    );
    const chip = screen.getByTestId(CHIP);
    expect(chip).toHaveTextContent(CONTENT_UNAVAILABLE_VALUE);
    expect(screen.queryByText(/preview shown/)).toBeNull();

    fireEvent.mouseOver(chip);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "The full input of this trace could not be loaded.",
    );
    expect(tooltip).not.toHaveTextContent(/shortened preview/);
  });
});
