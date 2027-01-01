import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import UpdatedAgo from "../UpdatedAgo";

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

it("counts up from the last refresh and starts again on a new one", () => {
  const { rerender } = render(<UpdatedAgo at={Date.now()} />);
  const pass = (minutes) => act(() => vi.advanceTimersByTime(minutes * 60000));

  expect(screen.getByText("Updated just now")).toBeInTheDocument();
  pass(1);
  expect(screen.getByText("Updated 1 minute ago")).toBeInTheDocument();
  pass(1);
  expect(screen.getByText("Updated 2 minutes ago")).toBeInTheDocument();
  pass(60);
  expect(screen.getByText("Updated 1 hour ago")).toBeInTheDocument();

  rerender(<UpdatedAgo at={Date.now()} />);
  expect(screen.getByText("Updated just now")).toBeInTheDocument();
});

it("does not announce automatic background updates to screen readers unless announce is set", () => {
  const { rerender } = render(<UpdatedAgo at={Date.now()} />);
  expect(screen.getByText("Updated just now")).toHaveAttribute(
    "aria-live",
    "off",
  );

  rerender(<UpdatedAgo at={Date.now()} announce />);
  expect(screen.getByText("Updated just now")).toHaveAttribute(
    "aria-live",
    "polite",
  );

  act(() => vi.advanceTimersByTime(60000));
  expect(screen.getByText("Updated 1 minute ago")).toHaveAttribute(
    "aria-live",
    "off",
  );
});
