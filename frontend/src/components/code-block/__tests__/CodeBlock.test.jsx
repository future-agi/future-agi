import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import CodeBlock from "../CodeBlock";

const CMD =
  "fagi sim run --env env-1 --suite <suite-version-id> --trials 4 --dry-run";

afterEach(cleanup);

describe("CodeBlock hangingIndent", () => {
  it("wraps a command only between words, keeping each flag with its value", () => {
    render(
      <CodeBlock code={CMD} ariaLabel="Copy command" wrap hangingIndent />,
    );
    const pre = document.querySelector("pre");
    const runs = [...pre.querySelectorAll("span")].map((s) => s.textContent);
    expect(runs).toEqual([
      "fagi",
      "sim",
      "run",
      "--env env-1",
      "--suite <suite-version-id>",
      "--trials 4",
      "--dry-run",
    ]);
    // The text a selection copies is the command as written.
    expect(pre.textContent).toBe(CMD);
    expect(getComputedStyle(pre).whiteSpace).toBe("pre-wrap");
  });

  it("copies the single-line command", () => {
    const writeText = vi.fn();
    Object.assign(navigator, { clipboard: { writeText } });
    render(
      <CodeBlock code={CMD} ariaLabel="Copy command" wrap hangingIndent />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Copy command" }));
    expect(writeText).toHaveBeenCalledWith(CMD);
  });

  it("leaves multi-line code and plain wrap as they were", () => {
    render(<CodeBlock code={"a = 1\nb = 2"} wrap hangingIndent />);
    expect(document.querySelectorAll("pre span")).toHaveLength(0);
    cleanup();
    render(<CodeBlock code={CMD} wrap />);
    expect(document.querySelectorAll("pre span")).toHaveLength(0);
  });
});

describe("CodeBlock quietScrollbar", () => {
  it("keeps code unwrapped and scrollable with a thin scrollbar", () => {
    render(<CodeBlock code={CMD} quietScrollbar />);
    const pre = document.querySelector("pre");
    expect(getComputedStyle(pre).whiteSpace).toBe("pre");
    expect(getComputedStyle(pre).overflowX).toBe("auto");
    expect(getComputedStyle(pre).scrollbarWidth).toBe("thin");
  });
});

describe("CodeBlock clipboard handling", () => {
  it("shows failure feedback and skips onCopy when clipboard write is refused", async () => {
    const writeText = vi
      .fn()
      .mockRejectedValue(new DOMException("Write permission denied", "NotAllowedError"));
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const onCopy = vi.fn();

    render(<CodeBlock code={CMD} copyLabel="Copy" onCopy={onCopy} />);
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Couldn't copy" }),
      ).toBeInTheDocument();
    });
    expect(onCopy).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", { name: "Copied" }),
    ).not.toBeInTheDocument();
  });

  it("shows Copied and calls onCopy when clipboard write succeeds", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const onCopy = vi.fn();

    render(<CodeBlock code={CMD} copyLabel="Copy" onCopy={onCopy} />);
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Copied" }),
      ).toBeInTheDocument();
    });
    expect(onCopy).toHaveBeenCalledTimes(1);
  });
});
