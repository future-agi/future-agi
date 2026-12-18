/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { CONTENT_UNAVAILABLE_VALUE } from "src/components/traceDetailDrawer/contentUnavailable";
import WidgetCanvas from "../WidgetCanvas";

// Shows exactly the values the resolved widget hands to its renderer.
vi.mock("../WidgetRenderer", () => ({
  default: ({ widget }) => (
    <div data-testid={`widget-${widget.id}`}>
      {(widget.config?.items || []).map((item) => item.value).join(" | ")}
    </div>
  ),
}));

// No analysis requests or polling.
vi.mock("../useDynamicAnalysis", () => ({
  default: () => {},
  runAnalysis: vi.fn(),
}));

const CHIP = "content-unavailable-chip";
// The stored, shortened preview of a span side the backend could not read.
const PREVIEW = "What is the refund pol";

const inputWidget = {
  id: "kv",
  type: "key_value",
  position: { col: 0, colSpan: 12 },
  dataBinding: { items: [{ key: "Input", valuePath: "rootSpan.input" }] },
};

const nameWidget = {
  id: "name",
  type: "key_value",
  position: { col: 0, colSpan: 6 },
  dataBinding: { items: [{ key: "Name", valuePath: "rootSpan.name" }] },
};

const notesWidget = {
  id: "notes",
  type: "markdown",
  position: { col: 6, colSpan: 6 },
  config: { content: "Notes" },
};

const traceData = (marker) => ({
  spans: [
    {
      observation_span: {
        id: "root",
        name: "agent",
        input: PREVIEW,
        ...(marker !== undefined && { content_unavailable: marker }),
      },
      children: [],
    },
  ],
});

const renderCanvas = (widgets, marker) =>
  render(
    <WidgetCanvas
      widgets={widgets}
      traceData={traceData(marker)}
      traceId="trace-1"
    />,
  );

const widgetText = (id) => screen.getByTestId(`widget-${id}`).textContent;
// The bordered card that holds a widget.
const cardOf = (id) => screen.getByTestId(`widget-${id}`).parentElement;

describe("WidgetCanvas content_unavailable", () => {
  it("unit: marks a widget that read a preview-only side, and never shows the preview", () => {
    renderCanvas([inputWidget], ["input"]);

    const widget = screen.getByTestId("widget-kv");
    expect(widget.textContent).toBe(CONTENT_UNAVAILABLE_VALUE);
    expect(widget).not.toHaveTextContent(PREVIEW);

    const chip = screen.getByTestId(CHIP);
    expect(chip).toHaveTextContent(/^Full content unavailable$/);
    expect(chip).not.toHaveTextContent(/preview shown/);
    // Rendered in its own row above the widget
    expect(cardOf("kv").firstElementChild).toContainElement(chip);
  });

  it("unit: shows an inline span's value with no chip and no extra row", () => {
    renderCanvas([inputWidget]);

    expect(widgetText("kv")).toBe(PREVIEW);
    expect(screen.queryByTestId(CHIP)).not.toBeInTheDocument();
    expect(cardOf("kv").children).toHaveLength(1);
  });

  it("unit: shows no chip when only a side the widget does not read is unavailable", () => {
    renderCanvas([inputWidget], ["output"]);

    expect(widgetText("kv")).toBe(PREVIEW);
    expect(screen.queryByTestId(CHIP)).not.toBeInTheDocument();
  });

  it("unit: marks only the card of the widget that read the unavailable side", () => {
    renderCanvas([inputWidget, nameWidget, notesWidget], ["input"]);

    expect(screen.getAllByTestId(CHIP)).toHaveLength(1);
    expect(within(cardOf("kv")).getByTestId(CHIP)).toBeInTheDocument();
    expect(within(cardOf("name")).queryByTestId(CHIP)).not.toBeInTheDocument();
    expect(within(cardOf("notes")).queryByTestId(CHIP)).not.toBeInTheDocument();
    expect(cardOf("name").children).toHaveLength(1);
    expect(cardOf("notes").children).toHaveLength(1);
    expect(widgetText("kv")).toBe(CONTENT_UNAVAILABLE_VALUE);
    expect(widgetText("name")).toBe("agent");
  });

  it.each([
    ["an unknown side", ["bogus"]],
    ["a non-array", "input"],
  ])(
    "unit: ignores a marker holding %s and shows the plain value",
    (_label, marker) => {
      renderCanvas([inputWidget], marker);

      expect(widgetText("kv")).toBe(PREVIEW);
      expect(screen.queryByTestId(CHIP)).not.toBeInTheDocument();
    },
  );
});
