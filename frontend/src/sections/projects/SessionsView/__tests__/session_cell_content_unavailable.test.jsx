import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SessionCellRenderer from "../SessionCellRenderer";

const row = Object.freeze({
  session_id: "s-1",
  first_message: "[preview]",
  last_message: "the full last message",
  content_unavailable: ["first_message"],
});

describe("session first/last message content_unavailable", () => {
  it("marks the first message cell when only its preview is available", () => {
    render(
      <SessionCellRenderer
        column={{ colId: "first_message" }}
        value={row.first_message}
        data={row}
      />,
    );
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(screen.getByText("[preview]")).toBeInTheDocument();
  });

  it("leaves the last message cell unmarked when it is full content", () => {
    render(
      <SessionCellRenderer
        column={{ colId: "last_message" }}
        value={row.last_message}
        data={row}
      />,
    );
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
    expect(screen.getByText("the full last message")).toBeInTheDocument();
  });

  it("leaves rows without the marker unchanged", () => {
    const inline = { session_id: "s-2", first_message: "hello" };
    render(
      <SessionCellRenderer
        column={{ colId: "first_message" }}
        value={inline.first_message}
        data={inline}
      />,
    );
    expect(screen.queryByTestId("content-unavailable-chip")).toBeNull();
  });
});
