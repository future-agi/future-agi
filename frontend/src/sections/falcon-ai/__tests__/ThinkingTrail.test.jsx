import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import ThinkingTrail from "../components/ThinkingTrail";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={`icon-${icon}`} />,
}));

describe("ThinkingTrail", () => {
  it("collapses consecutive tool calls into one summary row and classifies recovered errors as retried", () => {
    const toolCalls = [
      {
        call_id: "c1",
        tool_name: "list_projects",
        status: "error",
        result_summary: "validation error",
      },
      {
        call_id: "c2",
        tool_name: "list_projects",
        status: "completed",
        result_summary: "found 3 projects",
      },
    ];

    render(<ThinkingTrail toolCalls={toolCalls} isStreaming={false} />);

    const toggle = screen.getByRole("button");
    expect(toggle).toHaveTextContent("2 steps · 1 retried");
    expect(toggle).not.toHaveTextContent("failed");
    expect(screen.queryByText("found 3 projects")).not.toBeInTheDocument();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByTestId("icon-solar:restart-linear"),
    ).toBeInTheDocument();
  });

  it("reports unrecovered errors as failed", () => {
    const toolCalls = [
      {
        call_id: "c1",
        tool_name: "get_trace",
        status: "error",
        result_summary: "not found",
      },
    ];

    render(<ThinkingTrail toolCalls={toolCalls} isStreaming={false} />);

    expect(screen.getByRole("button")).toHaveTextContent("1 step · 1 failed");
  });

  it("shows live humanized activity while streaming", () => {
    const toolCalls = [
      {
        call_id: "c1",
        tool_name: "search_traces",
        status: "running",
      },
    ];

    render(<ThinkingTrail toolCalls={toolCalls} isStreaming />);

    expect(screen.getByRole("button")).toHaveTextContent("Searching traces…");
  });
});
