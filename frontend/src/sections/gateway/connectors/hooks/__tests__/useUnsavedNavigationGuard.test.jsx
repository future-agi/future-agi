import React from "react";
import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useNavigate } from "react-router-dom";

import { useUnsavedNavigationGuard } from "../useConnectorNavigationGuard";

/* eslint-disable react/prop-types */
function GuardHarness({ dirty, onDiscard }) {
  const navigate = useNavigate();
  const guard = useUnsavedNavigationGuard(dirty, onDiscard);
  return (
    <div>
      <button type="button" onClick={() => navigate("/other")}>
        Go away
      </button>
      {guard.open && (
        <div role="dialog">
          <button type="button" onClick={guard.keepEditing}>
            Keep editing
          </button>
          <button type="button" onClick={guard.discard}>
            Discard changes
          </button>
        </div>
      )}
    </div>
  );
}

function RouterlessHarness({ dirty }) {
  const guard = useUnsavedNavigationGuard(dirty, vi.fn());
  return <span data-testid="guard-open">{String(guard.open)}</span>;
}

describe("useUnsavedNavigationGuard", () => {
  it("blocks in-app navigation when dirty and completes navigation on discard", () => {
    const onDiscard = vi.fn();
    render(
      <MemoryRouter initialEntries={["/fallbacks"]}>
        <GuardHarness dirty onDiscard={onDiscard} />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Go away" }));
    expect(screen.getByRole("dialog")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(onDiscard).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Go away" }));
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(onDiscard).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("registers a beforeunload warning while dirty", () => {
    render(
      <MemoryRouter initialEntries={["/fallbacks"]}>
        <GuardHarness dirty onDiscard={vi.fn()} />
      </MemoryRouter>,
    );

    const event = new Event("beforeunload", { cancelable: true });
    act(() => {
      window.dispatchEvent(event);
    });
    expect(event.defaultPrevented).toBe(true);
  });

  it("renders safely outside a Router context", () => {
    render(<RouterlessHarness dirty />);
    expect(screen.getByTestId("guard-open").textContent).toBe("false");
  });
});
