import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import WidgetCanvas from "../WidgetCanvas";

vi.mock("../WidgetRenderer", () => ({
  // eslint-disable-next-line react/prop-types -- test stub
  default: ({ widget }) => (
    <div data-testid={`widget-${widget.id}`}>
      {(widget.config?.items || []).map((item) => item.value).join(" | ")}
    </div>
  ),
}));

vi.mock("../useDynamicAnalysis", () => ({
  default: () => {},
  runAnalysis: vi.fn(),
}));

const widgets = [
  {
    id: "kv",
    type: "key_value",
    position: { col: 0, colSpan: 12 },
    dataBinding: { items: [{ key: "Input", valuePath: "rootSpan.input" }] },
  },
];

const traceData = (marker) => ({
  spans: [
    {
      observation_span: {
        id: "root",
        name: "agent",
        input: "What is the refund pol",
        ...(marker && { content_unavailable: marker }),
      },
      children: [],
    },
  ],
});

// An items_v1 root whose input could not be rebuilt: the widget binds the
// unavailable value and the canvas marks it.
describe("WidgetCanvas content_unavailable marker", () => {
  it("unit: marks a widget bound to a preview-only side", () => {
    render(
      <WidgetCanvas
        widgets={widgets}
        traceData={traceData(["input"])}
        traceId="trace-1"
      />,
    );
    expect(screen.getByTestId("widget-kv")).toHaveTextContent(
      "Full content unavailable",
    );
    expect(screen.getByTestId("widget-kv")).not.toHaveTextContent(
      "What is the refund pol",
    );
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
  });

  it("unit: shows no marker for an inline span", () => {
    render(
      <WidgetCanvas
        widgets={widgets}
        traceData={traceData(null)}
        traceId="trace-1"
      />,
    );
    expect(screen.getByTestId("widget-kv")).toHaveTextContent(
      "What is the refund pol",
    );
    expect(
      screen.queryByTestId("content-unavailable-chip"),
    ).not.toBeInTheDocument();
  });
});
