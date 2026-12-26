// The Sessions list calls a session by its own name; the session window showed
// only the internal id.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

vi.mock("src/components/observeComments/ObserveCommentsButton", () => ({
  default: () => null,
}));
vi.mock("src/components/share-dialog", () => ({ ShareDialog: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

const { default: Header } = await import("../Header");

const SESSION_ID = "0b8aba47-6204-567a-9168-4785323824d3";

describe("Session drawer header name", () => {
  it("shows the session's own name beside its id", () => {
    render(
      <Header
        rowData={{ session_id: SESSION_ID }}
        sessionName="clk-sess-5"
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText("clk-sess-5")).toBeInTheDocument();
    expect(screen.getByText(SESSION_ID)).toBeInTheDocument();
  });

  // The list answers `session_name: null` for a session without a name.
  it.each([[null], [undefined], [SESSION_ID]])(
    "shows the id once when the name is %s",
    (sessionName) => {
      render(
        <Header
          rowData={{ session_id: SESSION_ID }}
          sessionName={sessionName}
          onClose={vi.fn()}
        />,
      );
      expect(screen.getAllByText(SESSION_ID)).toHaveLength(1);
    },
  );
});
