import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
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
});
