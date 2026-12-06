import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import React from "react";
import MovedToInsightsNotice, {
  OldPageMovedNotice,
  movedNoticeKey,
} from "../MovedToInsightsNotice";
import { setInsightsHubOverride } from "../insightsHubFlag";

const auth = vi.hoisted(() => ({ user: { id: "u1" } }));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ user: auth.user }),
}));

describe("MovedToInsightsNotice", () => {
  beforeEach(() => {
    localStorage.clear();
    auth.user = { id: "u1" };
  });
  afterEach(() => {
    setInsightsHubOverride(null);
    cleanup();
  });

  it("shows nothing with the flag off", () => {
    setInsightsHubOverride(false);
    render(<MovedToInsightsNotice tab="reports" projectId="p1" />);
    expect(screen.queryByText(/moving to the Insights page/)).toBeNull();
  });

  it("shows the notice with the flag on", () => {
    setInsightsHubOverride(true);
    render(<MovedToInsightsNotice tab="reports" projectId="p1" />);
    expect(
      screen.getByText(/Insights reports are moving to the Insights page/),
    ).toBeVisible();
  });

  it("maps old page segments to the matching tab link", () => {
    setInsightsHubOverride(true);
    const { unmount } = render(
      <OldPageMovedNotice segment="insights" projectId="p1" />,
    );
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports",
    );
    unmount();
    const second = render(<OldPageMovedNotice segment="ask" projectId="p1" />);
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/ask",
    );
    second.unmount();
    render(<OldPageMovedNotice segment="traces" projectId="p1" />);
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("links the old Insights page to Reports and Ask to Ask", () => {
    setInsightsHubOverride(true);
    const { unmount } = render(
      <MovedToInsightsNotice tab="reports" projectId="p1" />,
    );
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports",
    );
    unmount();
    render(<MovedToInsightsNotice tab="ask" projectId="p1" />);
    expect(screen.getByText(/Ask is moving to the Insights page/)).toBeVisible();
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/ask",
    );
  });

  it("hides on dismiss and remembers it for that user and page only", () => {
    setInsightsHubOverride(true);
    const { unmount } = render(
      <MovedToInsightsNotice tab="reports" projectId="p1" />,
    );
    fireEvent.click(screen.getByRole("button", { name: /close/i }));
    expect(screen.queryByText(/moving to the Insights page/)).toBeNull();
    expect(localStorage.getItem(movedNoticeKey("reports", "u1"))).toBe("1");
    unmount();

    render(<MovedToInsightsNotice tab="reports" projectId="p1" />);
    expect(screen.queryByText(/moving to the Insights page/)).toBeNull();
    cleanup();

    render(<MovedToInsightsNotice tab="ask" projectId="p1" />);
    expect(screen.getByText(/moving to the Insights page/)).toBeVisible();
    cleanup();

    auth.user = { id: "u2" };
    render(<MovedToInsightsNotice tab="reports" projectId="p1" />);
    expect(screen.getByText(/moving to the Insights page/)).toBeVisible();
  });

  it("still hides for the session when storage throws", () => {
    setInsightsHubOverride(true);
    const spy = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new Error("blocked");
      });
    render(<MovedToInsightsNotice tab="ask" projectId="p1" />);
    fireEvent.click(screen.getByRole("button", { name: /close/i }));
    expect(screen.queryByText(/moving to the Insights page/)).toBeNull();
    spy.mockRestore();
  });
});
