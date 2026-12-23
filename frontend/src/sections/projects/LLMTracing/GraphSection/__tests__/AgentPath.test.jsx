import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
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

  it("ignores clicks on the synthetic Other nodes aggregate bar while keeping real nodes clickable", () => {
    const onNodeClick = vi.fn();
    const { container } = render(
      <AgentPath
        data={{
          nodes: [
            { id: "agent:root", name: "root", type: "agent", span_count: 5 },
            { id: "tool:lookup", name: "lookup", type: "tool", span_count: 3 },
            {
              id: "aggregate:__other_nodes__",
              name: "Other nodes",
              type: "aggregate",
              is_aggregate: true,
              member_count: 7,
              span_count: 10,
            },
          ],
          edges: [
            {
              source: "agent:root",
              target: "tool:lookup",
              transition_count: 3,
            },
            {
              source: "agent:root",
              target: "aggregate:__other_nodes__",
              transition_count: 10,
            },
          ],
          path_edges: [],
        }}
        isLoading={false}
        isError={false}
        onNodeClick={onNodeClick}
      />,
    );

    const nodes = container.querySelectorAll("g.agent-path-node");
    const otherNodeGroup = Array.from(nodes).find((el) =>
      el.textContent?.includes("Other nodes"),
    );
    const lookupNodeGroup = Array.from(nodes).find((el) =>
      el.textContent?.includes("lookup"),
    );

    expect(otherNodeGroup).toBeTruthy();
    expect(lookupNodeGroup).toBeTruthy();
    expect(otherNodeGroup.style.cursor).toBe("default");
    expect(lookupNodeGroup.style.cursor).toBe("pointer");

    fireEvent.click(otherNodeGroup);
    expect(onNodeClick).not.toHaveBeenCalled();

    fireEvent.click(lookupNodeGroup);
    expect(onNodeClick).toHaveBeenCalledTimes(1);
    expect(onNodeClick).toHaveBeenCalledWith(
      expect.objectContaining({ id: "tool:lookup", type: "tool" }),
    );
  });
});
