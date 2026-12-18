import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import EmptyState from "../EmptyState";

afterEach(cleanup);

const quickstart = {
  title: "Or send from code",
  snippets: [{ label: "Python", code: "print('hello')" }],
};

describe("EmptyState Quickstart copy", () => {
  it("reports failure and does not show copied when clipboard write is refused", async () => {
    const writeText = vi
      .fn()
      .mockRejectedValue(
        new DOMException("Write permission denied", "NotAllowedError"),
      );
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    render(
      <EmptyState
        title="No datasets yet"
        description="Create a dataset or send rows from code."
        quickstart={quickstart}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Copy code" }));

    await waitFor(() => {
      expect(screen.getByRole("status")).toHaveTextContent(
        "Could not copy. Press Ctrl+C (Cmd+C on Mac) to copy the selected code.",
      );
    });
  });

  it("does not show failure status when clipboard write succeeds", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    render(
      <EmptyState
        title="No datasets yet"
        description="Create a dataset or send rows from code."
        quickstart={quickstart}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Copy code" }));

    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith("print('hello')");
    });
    expect(screen.getByRole("status")).toHaveTextContent("Copied");
  });
});
