// The session drawer header carries the session's comment button.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

const h = vi.hoisted(() => ({ props: vi.fn() }));

vi.mock("src/components/observeComments/ObserveCommentsButton", () => ({
  default: (props) => {
    h.props(props);
    return <button type="button">session comments</button>;
  },
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

const { default: Header } = await import("../Header");

describe("Session drawer header comments", () => {
  it("offers the session's comment thread", () => {
    render(
      <Header
        rowData={{ session_id: "session-1" }}
        onClose={vi.fn()}
        projectId="project-1"
        sessionId="session-1"
      />,
    );
    expect(screen.getByText("session comments")).toBeInTheDocument();
    expect(h.props).toHaveBeenLastCalledWith({
      projectId: "project-1",
      targetType: "session",
      targetId: "session-1",
    });
  });

  it("leaves it out until the project is known", () => {
    h.props.mockClear();
    render(
      <Header
        rowData={{ session_id: "session-1" }}
        onClose={vi.fn()}
        sessionId="session-1"
      />,
    );
    expect(h.props).not.toHaveBeenCalled();
  });
});
