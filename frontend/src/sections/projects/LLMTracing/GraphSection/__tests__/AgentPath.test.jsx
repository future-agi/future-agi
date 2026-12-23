import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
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

  it("shows the paused status message instead of empty state when polling pauses before data arrives", () => {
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

  it("keeps rendered agent path visible when polling pauses with existing data", () => {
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
