import React from "react";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";
import { AGGREGATION_POLLING_PAUSED_MESSAGE } from "src/utils/queryReadState";
import AgentPath from "../AgentPath";

describe("AgentPath failure state", () => {
  it("shows loading before validating absent pending data", () => {
    render(<AgentPath data={undefined} isLoading isError={false} />);

    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    expect(screen.getByText("Loading graph data…")).toBeInTheDocument();
  });

  it("shows a sanitized retry message instead of a false empty state", () => {
    render(<AgentPath data={undefined} isLoading={false} isError />);

    expect(
      screen.getByText(
        "We couldn't load the agent path. Please retry in a moment.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No agent path data available for this time range"),
    ).not.toBeInTheDocument();
  });

  it("gives the server's reason where asking again would not help", () => {
    render(<AgentPath isLoading={false} isError refusal="Too many calls." />);

    expect(screen.getByText("Too many calls.")).toBeInTheDocument();
    expect(screen.queryByText(/Please retry/)).not.toBeInTheDocument();
  });

  it("shows the exact empty state after a completed query", () => {
    render(
      <AgentPath
        data={{ nodes: [], edges: [], path_edges: [] }}
        isLoading={false}
        isError={false}
      />,
    );

    expect(
      screen.getByText("No agent path data available for this time range"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("renders the current exact hierarchy payload as a path-style flow", () => {
    const { container } = render(
      <AgentPath
        data={{
          nodes: [
            { id: "agent:root", name: "root", type: "agent", span_count: 2 },
            { id: "tool:lookup", name: "lookup", type: "tool", span_count: 1 },
          ],
          edges: [
            {
              source: "agent:root",
              target: "tool:lookup",
              transition_count: 1,
            },
          ],
          path_edges: [],
        }}
        isLoading={false}
        isError={false}
      />,
    );

    expect(
      screen.queryByText("No agent path data available for this time range"),
    ).not.toBeInTheDocument();
    expect(container.querySelector("svg")).toBeInTheDocument();
  });

  it("renders the sanitized error message instead of crashing when layout throws", () => {
    render(
      <AgentPath
        data={{
          nodes: [{ id: "writer", name: "writer", type: "agent", span_count: 1 }],
          edges: [
            {
              source: "planner",
              target: "writer",
              transition_count: 1,
            },
          ],
          path_edges: [],
        }}
        isLoading={false}
        isError={false}
      />,
    );

    expect(
      screen.getByText(
        "We couldn't load the agent path. Please retry in a moment.",
      ),
    ).toBeInTheDocument();
  });

  it("shows the paused-polling status message instead of empty state when data is absent", () => {
    render(
      <AgentPath
        data={undefined}
        isLoading={false}
        isError={false}
        pollingPaused
      />,
    );

    expect(screen.getByRole("status")).toHaveTextContent(
      AGGREGATION_POLLING_PAUSED_MESSAGE,
    );
    expect(
      screen.queryByText("No agent path data available for this time range"),
    ).not.toBeInTheDocument();
  });

  it("draws a refusal alone, though polling is paused too", () => {
    render(
      <AgentPath
        isLoading={false}
        isError
        refusal="Too many calls."
        pollingPaused
      />,
    );

    expect(screen.getByText("Too many calls.")).toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("draws a pause alone, though the last read was refused", () => {
    render(
      <AgentPath
        isLoading={false}
        isError={false}
        refusal="Too many calls."
        pollingPaused
      />,
    );

    expect(screen.getByRole("status")).toHaveTextContent(
      AGGREGATION_POLLING_PAUSED_MESSAGE,
    );
    expect(screen.queryByText("Too many calls.")).not.toBeInTheDocument();
  });

  it("keeps rendering the agent path flow when polling is paused with existing data", () => {
    const { container } = render(
      <AgentPath
        data={{
          nodes: [
            { id: "agent:root", name: "root", type: "agent", span_count: 2 },
            { id: "tool:lookup", name: "lookup", type: "tool", span_count: 1 },
          ],
          edges: [
            {
              source: "agent:root",
              target: "tool:lookup",
              transition_count: 1,
            },
          ],
          path_edges: [],
        }}
        isLoading={false}
        isError={false}
        pollingPaused
      />,
    );

    expect(container.querySelector("svg")).toBeInTheDocument();
    expect(
      screen.queryByText(AGGREGATION_POLLING_PAUSED_MESSAGE),
    ).not.toBeInTheDocument();
  });
});

describe("AgentPath node click filtering", () => {
  const pathWithOverflow = {
    nodes: [
      { id: "agent:root", name: "root", type: "agent", span_count: 5 },
      {
        id: "aggregate:other",
        name: "Other nodes",
        type: "aggregate",
        is_aggregate: true,
        member_count: 14,
        span_count: 10,
      },
    ],
    edges: [
      {
        source: "agent:root",
        target: "aggregate:other",
        transition_count: 4,
      },
    ],
    path_edges: [],
  };

  it("filters normal nodes and ignores clicks on the aggregate overflow bar", () => {
    const onNodeClick = vi.fn();
    render(
      <AgentPath
        data={pathWithOverflow}
        isLoading={false}
        isError={false}
        onNodeClick={onNodeClick}
      />,
    );

    const normalNode = screen.getByText("root").closest("g.agent-path-node");
    const overflowNode = screen
      .getByText("Other nodes")
      .closest("g.agent-path-node");

    expect(normalNode).toHaveStyle({ cursor: "pointer" });
    expect(normalNode).toHaveClass("agent-path-node--interactive");
    expect(overflowNode).toHaveStyle({ cursor: "default" });
    expect(overflowNode).not.toHaveClass("agent-path-node--interactive");

    fireEvent.click(overflowNode);
    expect(onNodeClick).not.toHaveBeenCalled();

    fireEvent.click(normalNode);
    expect(onNodeClick).toHaveBeenCalledTimes(1);
    expect(onNodeClick).toHaveBeenCalledWith(
      expect.objectContaining({ id: "agent:root", type: "agent" }),
    );
  });

  it("keeps the fullscreen dialog open when clicking the aggregate overflow bar", async () => {
    const onNodeClick = vi.fn();
    const { container } = render(
      <AgentPath
        data={pathWithOverflow}
        isLoading={false}
        isError={false}
        onNodeClick={onNodeClick}
      />,
    );

    const inlineChart = container
      .querySelector(".agent-path-node")
      .closest("svg");
    fireEvent.mouseOver(inlineChart);
    fireEvent.click(screen.getByTitle("Fullscreen"));

    const dialog = await screen.findByRole("dialog");
    const fsOverflow = within(dialog)
      .getByText("Other nodes")
      .closest("g.agent-path-node");
    fireEvent.click(fsOverflow);

    expect(onNodeClick).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    const fsNormal = within(dialog)
      .getByText("root")
      .closest("g.agent-path-node");
    fireEvent.click(fsNormal);

    expect(onNodeClick).toHaveBeenCalledTimes(1);
    expect(onNodeClick).toHaveBeenCalledWith(
      expect.objectContaining({ id: "agent:root", type: "agent" }),
    );
  });
});
