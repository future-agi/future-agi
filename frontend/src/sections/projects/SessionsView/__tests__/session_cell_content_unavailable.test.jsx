import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SessionCellRenderer from "../SessionCellRenderer";

const CHIP = "content-unavailable-chip";

const PREVIEW_ROW = Object.freeze({
  session_id: "session-1",
  first_message: "[preview]",
  last_message: "the full last message",
  content_unavailable: Object.freeze(["first_message"]),
});

const renderCell = (colId, row) =>
  render(
    <SessionCellRenderer
      column={{ colId }}
      value={row?.[colId]}
      data={row}
    />,
  );

describe("session message cells with unavailable content", () => {
  it("marks the first message cell when only its preview is available", () => {
    renderCell("first_message", PREVIEW_ROW);

    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(screen.getByText("[preview]")).toBeInTheDocument();
  });

  it("leaves the last message cell unmarked when it is full content", () => {
    renderCell("last_message", PREVIEW_ROW);

    expect(screen.queryByTestId(CHIP)).toBeNull();
    expect(screen.getByText("the full last message")).toBeInTheDocument();
  });

  it("leaves rows without the marker unchanged", () => {
    const row = Object.freeze({
      session_id: "session-2",
      first_message: "hello there",
      last_message: "goodbye",
    });
    renderCell("first_message", row);

    expect(screen.queryByTestId(CHIP)).toBeNull();
    expect(screen.getByText("hello there")).toBeInTheDocument();
  });

  it("marks both message columns when both sides are listed", () => {
    const row = Object.freeze({
      session_id: "session-3",
      first_message: "[first preview]",
      last_message: "[last preview]",
      content_unavailable: Object.freeze(["first_message", "last_message"]),
    });

    const { unmount } = renderCell("first_message", row);
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(screen.getByText("[first preview]")).toBeInTheDocument();
    unmount();

    renderCell("last_message", row);
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(screen.getByText("[last preview]")).toBeInTheDocument();
  });

  it("still marks an empty preview and keeps the placeholder", () => {
    const row = Object.freeze({
      session_id: "session-4",
      first_message: "",
      last_message: "the full last message",
      content_unavailable: Object.freeze(["first_message"]),
    });
    renderCell("first_message", row);

    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(screen.getByText("-")).toBeInTheDocument();
  });

  it("never marks a message cell for unknown or other side names", () => {
    const row = Object.freeze({
      session_id: "session-5",
      first_message: "hello there",
      content_unavailable: Object.freeze(["first_msg", "input", 42]),
    });
    renderCell("first_message", row);

    expect(screen.queryByTestId(CHIP)).toBeNull();
    expect(screen.getByText("hello there")).toBeInTheDocument();
  });

  it("never marks columns other than the two message columns", () => {
    const row = Object.freeze({
      session_id: "session-6",
      input: "some input",
      content_unavailable: Object.freeze(["input"]),
    });
    renderCell("input", row);

    expect(screen.queryByTestId(CHIP)).toBeNull();
    expect(screen.getByText("some input")).toBeInTheDocument();
  });

  it("renders without row data", () => {
    render(
      <SessionCellRenderer column={{ colId: "first_message" }} value="hi" />,
    );

    expect(screen.queryByTestId(CHIP)).toBeNull();
    expect(screen.getByText("hi")).toBeInTheDocument();
  });
});
