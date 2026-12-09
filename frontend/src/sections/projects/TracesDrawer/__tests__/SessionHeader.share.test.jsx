import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import Header from "../Header";

vi.mock("src/components/observeComments/ObserveCommentsButton", () => ({
  default: () => null,
}));

vi.mock("src/components/share-dialog", () => ({
  // eslint-disable-next-line react/prop-types -- a test stub of ShareDialog
  ShareDialog: ({ open, resourceType, resourceId }) =>
    open ? (
      <div data-testid="share-dialog">{`${resourceType}:${resourceId}`}</div>
    ) : null,
}));

const base = {
  rowData: { session_id: "sess-1" },
  projectId: "p1",
  sessionId: "sess-1",
  onClose: () => {},
};

describe("session header share", () => {
  it("opens the share dialog for the session", async () => {
    render(<Header {...base} />);
    expect(screen.queryByTestId("share-dialog")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /share/i }));
    expect(screen.getByTestId("share-dialog")).toHaveTextContent(
      "session:sess-1",
    );
  });

  it("hides Share without a session id", () => {
    render(<Header {...base} sessionId={undefined} />);
    expect(screen.queryByRole("button", { name: /share/i })).toBeNull();
  });
});
