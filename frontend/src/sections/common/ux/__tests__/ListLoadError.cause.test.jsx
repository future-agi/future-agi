import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import ListLoadError from "../ListLoadError";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const serverError = Object.assign(new Error("Request failed"), {
  response: { status: 500, data: { result: "boom" } },
});
const offline = Object.assign(new Error("Network Error"), {
  code: "ERR_NETWORK",
});

describe("list load error says what went wrong", () => {
  it("a server error says to try again in a moment, not to check the connection", () => {
    render(
      <ListLoadError thing="datasets" error={serverError} onRetry={() => {}} />,
    );
    expect(screen.getByText(/Try again in a moment/)).toBeVisible();
    expect(screen.queryByText(/check your connection/i)).toBeNull();
  });

  it("a request that never reached the server asks to check the connection", () => {
    render(
      <ListLoadError thing="datasets" error={offline} onRetry={() => {}} />,
    );
    expect(screen.getByText(/check your connection/i)).toBeVisible();
  });

  it("a browser that is offline asks to check the connection whatever the error", () => {
    vi.spyOn(window.navigator, "onLine", "get").mockReturnValue(false);
    render(
      <ListLoadError thing="datasets" error={serverError} onRetry={() => {}} />,
    );
    expect(screen.getByText(/check your connection/i)).toBeVisible();
  });

  it("the offline sentence ends in a non-breaking space so 'again.' never wraps alone", () => {
    const { container } = render(
      <ListLoadError thing="datasets" cause="offline" />,
    );
    expect(container.textContent).toContain("and try\u00a0again.");
  });

  it("an explicit cause wins over the error", () => {
    render(<ListLoadError thing="datasets" cause="server" error={offline} />);
    expect(screen.getByText(/Try again in a moment/)).toBeVisible();
  });

  it("never says 'Nothing was changed' for a read that failed", () => {
    const { container } = render(
      <ListLoadError thing="datasets" error={serverError} onRetry={() => {}} />,
    );
    expect(container).not.toHaveTextContent("Nothing was changed");
  });

  it("an answered failure reads exactly 'Try again in a moment.'", () => {
    render(<ListLoadError thing="datasets" error={serverError} />);
    expect(screen.getByText("Try again in a moment.")).toBeVisible();
  });

  it("no response reads exactly the offline line", () => {
    render(<ListLoadError thing="datasets" error={offline} />);
    expect(
      screen.getByText(
        "You appear to be offline. Check your connection and try again.",
      ),
    ).toBeVisible();
  });
});
