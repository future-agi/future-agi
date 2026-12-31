import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import CopyableCommand from "../CopyableCommand";

const COMMAND = "omega dev --no-open --embed-origin http://localhost:3000";

let clipboardDescriptor;
let execDescriptor;

function withClipboardApi(implementation) {
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn(implementation) },
  });
}

function withMissingClipboardApi() {
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: undefined,
  });
}

function withExecCommand(result) {
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: vi.fn(() => result),
  });
}

function renderCommand() {
  return render(<CopyableCommand command={COMMAND} testId="command" />);
}

async function clickCopy() {
  await act(async () => {
    fireEvent.click(screen.getByTestId("command-copy"));
  });
}

beforeEach(() => {
  clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  execDescriptor = Object.getOwnPropertyDescriptor(document, "execCommand");
  window.getSelection().removeAllRanges();
});

afterEach(() => {
  vi.useRealTimers();
  if (clipboardDescriptor)
    Object.defineProperty(navigator, "clipboard", clipboardDescriptor);
  else delete navigator.clipboard;
  if (execDescriptor)
    Object.defineProperty(document, "execCommand", execDescriptor);
  else delete document.execCommand;
});

describe("CopyableCommand clipboard feedback", () => {
  it("shows copied feedback and clears prior failure", async () => {
    const writeText = vi.fn(() => Promise.reject(new Error("denied")));
    withClipboardApi(writeText);
    withExecCommand(false);
    renderCommand();

    await clickCopy();
    expect(screen.getByTestId("command-failure")).toHaveTextContent(
      "Cmd/Ctrl+C",
    );

    writeText.mockImplementation(() => Promise.resolve());
    await clickCopy();

    expect(screen.queryByTestId("command-failure")).toBeNull();
    expect(screen.getByTestId("command")).toHaveTextContent("omega dev");
    expect(
      screen.getByTestId("command").querySelector('[data-studio-icon="check"]'),
    ).toBeInTheDocument();
  });

  it("reports manual-copy guidance when both paths fail", async () => {
    withClipboardApi(() => Promise.reject(new Error("denied")));
    withExecCommand(false);
    renderCommand();

    await clickCopy();

    expect(
      screen.getByTestId("command").querySelector('[data-studio-icon="check"]'),
    ).toBeNull();
    expect(screen.getByTestId("command-failure")).toHaveTextContent(
      "Copy failed. Press Cmd/Ctrl+C to copy manually.",
    );
    expect(window.getSelection().toString()).toBe(COMMAND);
    expect(document.execCommand).toHaveBeenCalledWith("copy");
  });

  it("shows copied feedback when the plain HTTP fallback succeeds", async () => {
    withMissingClipboardApi();
    withExecCommand(true);
    renderCommand();

    await clickCopy();

    expect(
      screen.getByTestId("command").querySelector('[data-studio-icon="check"]'),
    ).toBeInTheDocument();
    expect(document.execCommand).toHaveBeenCalledWith("copy");
  });

  it("clears failure guidance after a successful retry", async () => {
    const writeText = vi
      .fn()
      .mockImplementationOnce(() => Promise.reject(new Error("denied")))
      .mockImplementationOnce(() => Promise.resolve());
    withClipboardApi(writeText);
    withExecCommand(false);
    renderCommand();

    await clickCopy();
    expect(screen.getByTestId("command-failure")).toBeInTheDocument();

    await clickCopy();

    expect(writeText).toHaveBeenCalledTimes(2);
    expect(screen.queryByTestId("command-failure")).toBeNull();
    expect(
      screen.getByTestId("command").querySelector('[data-studio-icon="check"]'),
    ).toBeInTheDocument();
  });

  it("cleans up the copied timer when unmounted", async () => {
    vi.useFakeTimers();
    withClipboardApi(() => Promise.resolve());
    const view = renderCommand();

    await clickCopy();
    expect(
      screen.getByTestId("command").querySelector('[data-studio-icon="check"]'),
    ).toBeInTheDocument();

    view.unmount();
    expect(vi.getTimerCount()).toBe(0);
  });
});
