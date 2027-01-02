import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import ThinkingTrail from "../components/ThinkingTrail";
import { HELD } from "../helpers/toolTrail";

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
    expect(screen.getByTestId("icon-solar:restart-linear")).toBeInTheDocument();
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

  it.each([
    [HELD.WAITING, "1 waiting for you", "This waits for your answer.", "clock"],
    [HELD.CANCELLED, "1 cancelled", "You cancelled this.", "check"],
    [HELD.ASKED, "1 needed your OK", "This needed your OK first", "check"],
  ])("a held step that is %s is neutral", (status, count, sentence, icon) => {
    const summary = `${sentence} It did not run.`;
    render(
      <ThinkingTrail
        toolCalls={[
          { call_id: "c1", tool_name: "list_datasets", status: "completed" },
          {
            call_id: "c2",
            tool_name: "delete_dataset",
            status,
            result_summary: summary,
          },
        ]}
      />,
    );
    const toggle = screen.getByRole("button");
    expect(toggle).toHaveTextContent(`2 steps · ${count}`);
    expect(toggle).not.toHaveTextContent("failed");
    expect(
      screen.getByTestId(`icon-solar:${icon}-circle-linear`),
    ).toBeInTheDocument();
    fireEvent.click(toggle);
    expect(screen.getAllByText(summary)[0]).toBeVisible();
    expect(
      screen.queryByTestId("icon-solar:danger-triangle-linear"),
    ).toBeNull();
  });
});
