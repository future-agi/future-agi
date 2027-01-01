import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import TraceTreeV2 from "../TraceTreeV2";

const originalScroll = Object.getOwnPropertyDescriptor(
  Element.prototype,
  "scrollIntoView",
);
beforeAll(() =>
  Object.defineProperty(Element.prototype, "scrollIntoView", {
    configurable: true,
    value: vi.fn(),
  }),
);
afterAll(() => {
  if (originalScroll) {
    Object.defineProperty(Element.prototype, "scrollIntoView", originalScroll);
  } else {
    delete Element.prototype.scrollIntoView;
  }
});

const spans = [
  {
    observation_span: {
      id: "root",
      name: "agent run",
      observation_type: "agent",
      status: "OK",
    },
    children: [
      {
        observation_span: {
          id: "database",
          name: "database lookup",
          observation_type: "tool",
          status: "OK",
        },
        children: [],
      },
      {
        observation_span: {
          id: "response",
          name: "render response",
          observation_type: "llm",
          status: "OK",
        },
        children: [],
      },
    ],
  },
];

describe("TraceTreeV2 search empty state", () => {
  it("shows an empty state and clears search without changing selection", () => {
    const onSelectSpan = vi.fn();
    render(
      <TraceTreeV2
        spans={spans}
        selectedSpanId="database"
        onSelectSpan={onSelectSpan}
      />,
    );

    const searchInput = screen.getByPlaceholderText("Search");
    fireEvent.change(searchInput, { target: { value: "missing span" } });
    expect(screen.getByText("No spans match this search")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Clear search" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(
      screen.queryByText("No spans match this search"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("database lookup")).toBeInTheDocument();
    expect(searchInput).toHaveFocus();
    expect(onSelectSpan).not.toHaveBeenCalled();
  });

  it("keeps an unnamed root visible when searching its displayed label", () => {
    render(
      <TraceTreeV2
        spans={[
          {
            observation_span: {
              id: "unnamed-root",
              name: "",
              observation_type: "agent",
              status: "OK",
            },
            children: [],
          },
        ]}
        selectedSpanId="unnamed-root"
        onSelectSpan={vi.fn()}
      />,
    );

    const searchInput = screen.getByPlaceholderText("Search");
    for (const query of ["unnamed", "unn"]) {
      fireEvent.change(searchInput, { target: { value: query } });
      expect(screen.getByText("unnamed")).toBeInTheDocument();
      expect(
        screen.queryByText("No spans match this search"),
      ).not.toBeInTheDocument();
    }
  });

  it("keeps matching spans and their retained ancestors without the empty state", () => {
    render(
      <TraceTreeV2
        spans={spans}
        selectedSpanId="root"
        onSelectSpan={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText("Search"), {
      target: { value: "database" },
    });
    expect(screen.getByText("agent run")).toBeInTheDocument();
    expect(screen.getByText("database lookup")).toBeInTheDocument();
    expect(screen.queryByText("render response")).not.toBeInTheDocument();
    expect(
      screen.queryByText("No spans match this search"),
    ).not.toBeInTheDocument();
  });

  it("does not show the zero-match state for empty or whitespace search", () => {
    render(
      <TraceTreeV2
        spans={spans}
        selectedSpanId="root"
        onSelectSpan={vi.fn()}
      />,
    );

    const searchInput = screen.getByPlaceholderText("Search");
    fireEvent.change(searchInput, { target: { value: "   " } });
    expect(
      screen.queryByText("No spans match this search"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("agent run")).toBeInTheDocument();
    expect(screen.getByText("database lookup")).toBeInTheDocument();
  });
});
