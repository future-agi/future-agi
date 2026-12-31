import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import Dialog from "@mui/material/Dialog";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import CopyButton from "./CopyButton";

const snackbar = vi.hoisted(() => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: snackbar.enqueueSnackbar,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="copy-icon" data-icon={icon} />,
}));

function createDeferred() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function setClipboard(value) {
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value,
  });
}

function setExecCommand(value) {
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value,
  });
}

function renderCopyButton() {
  return render(<CopyButton text="https://gateway.example.test" />);
}

describe("gateway settings CopyButton", () => {
  let clipboardDescriptor;
  let execCommandDescriptor;

  beforeEach(() => {
    vi.useFakeTimers();
    clipboardDescriptor = Object.getOwnPropertyDescriptor(
      navigator,
      "clipboard",
    );
    execCommandDescriptor = Object.getOwnPropertyDescriptor(
      document,
      "execCommand",
    );
    snackbar.enqueueSnackbar.mockReset();
    snackbar.enqueueSnackbar.mockImplementation((message) => {
      const status = document.createElement("div");
      status.dataset.testSnackbar = "true";
      status.setAttribute("role", "status");
      status.textContent = message;
      document.body.appendChild(status);
    });
  });

  afterEach(() => {
    cleanup();
    document
      .querySelectorAll('[data-test-snackbar="true"]')
      .forEach((node) => node.remove());
    if (clipboardDescriptor) {
      Object.defineProperty(navigator, "clipboard", clipboardDescriptor);
    } else {
      delete navigator.clipboard;
    }
    if (execCommandDescriptor) {
      Object.defineProperty(document, "execCommand", execCommandDescriptor);
    } else {
      delete document.execCommand;
    }
    vi.useRealTimers();
  });

  it("shows deferred HTTPS success and resets copied state", async () => {
    const deferred = createDeferred();
    const writeText = vi.fn(() => deferred.promise);
    setClipboard({ writeText });
    const view = renderCopyButton();
    const button = screen.getByRole("button", { name: "Copy" });

    await act(async () => {
      fireEvent.click(button);
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith("https://gateway.example.test");
    expect(screen.getByTestId("copy-icon")).toHaveAttribute(
      "data-icon",
      "solar:copy-linear",
    );

    await act(async () => {
      deferred.resolve();
      await deferred.promise;
    });
    expect(screen.getByTestId("copy-icon")).toHaveAttribute(
      "data-icon",
      "solar:check-circle-linear",
    );
    expect(vi.getTimerCount()).toBe(1);

    act(() => {
      vi.advanceTimersByTime(1999);
    });
    expect(screen.getByTestId("copy-icon")).toHaveAttribute(
      "data-icon",
      "solar:check-circle-linear",
    );
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(screen.getByTestId("copy-icon")).toHaveAttribute(
      "data-icon",
      "solar:copy-linear",
    );
    expect(vi.getTimerCount()).toBe(0);
    view.unmount();
  });

  it("keeps copied feedback working after StrictMode effect replay", async () => {
    setClipboard({ writeText: vi.fn(() => Promise.resolve()) });
    render(
      <React.StrictMode>
        <CopyButton text="https://gateway.example.test" />
      </React.StrictMode>,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      await Promise.resolve();
    });

    expect(screen.getByTestId("copy-icon")).toHaveAttribute(
      "data-icon",
      "solar:check-circle-linear",
    );
  });

  it("uses the plain-HTTP execCommand fallback", async () => {
    setClipboard(undefined);
    const execCommand = vi.fn(() => true);
    setExecCommand(execCommand);
    renderCopyButton();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      await Promise.resolve();
    });

    expect(execCommand).toHaveBeenCalledWith("copy");
    expect(screen.getByTestId("copy-icon")).toHaveAttribute(
      "data-icon",
      "solar:check-circle-linear",
    );
  });

  it("places the fallback textarea inside an open MUI dialog", async () => {
    setClipboard(undefined);
    let textareaContainer;
    const execCommand = vi.fn(() => {
      textareaContainer = document.activeElement?.parentElement;
      return true;
    });
    setExecCommand(execCommand);
    render(
      <Dialog open>
        <CopyButton text="https://gateway.example.test" />
      </Dialog>,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      await Promise.resolve();
    });

    expect(execCommand).toHaveBeenCalledWith("copy");
    expect(textareaContainer).toBe(screen.getByRole("dialog"));
    expect(textareaContainer).not.toBe(document.body);
  });

  it("shows visible failure feedback when both copy paths fail", async () => {
    setClipboard(undefined);
    setExecCommand(vi.fn(() => false));
    renderCopyButton();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      await Promise.resolve();
    });

    expect(screen.getByTestId("copy-icon")).toHaveAttribute(
      "data-icon",
      "solar:copy-linear",
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Couldn't copy. Copy it manually.",
    );
    expect(snackbar.enqueueSnackbar).toHaveBeenCalledWith(
      "Couldn't copy. Copy it manually.",
      { variant: "error" },
    );
  });

  it("shows failure feedback after a rejected Clipboard API call", async () => {
    const writeText = vi.fn(() => Promise.reject(new Error("denied")));
    setClipboard({ writeText });
    setExecCommand(vi.fn(() => false));
    renderCopyButton();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      await Promise.resolve();
    });

    expect(writeText).toHaveBeenCalledWith("https://gateway.example.test");
    expect(screen.getByRole("status")).toHaveTextContent(
      "Couldn't copy. Copy it manually.",
    );
  });

  it("clears the reset timer when unmounted after successful copy", async () => {
    setClipboard({ writeText: vi.fn(() => Promise.resolve()) });
    const view = renderCopyButton();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      await Promise.resolve();
    });
    expect(vi.getTimerCount()).toBe(1);

    view.unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("ignores stale completions and clears timers on unmount", async () => {
    const first = createDeferred();
    const second = createDeferred();
    const writeText = vi
      .fn()
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    setClipboard({ writeText });
    const view = renderCopyButton();
    const button = screen.getByRole("button", { name: "Copy" });

    await act(async () => {
      fireEvent.click(button);
      await Promise.resolve();
    });
    await act(async () => {
      fireEvent.click(button);
      await Promise.resolve();
    });

    await act(async () => {
      first.resolve();
      await first.promise;
    });
    expect(screen.getByTestId("copy-icon")).toHaveAttribute(
      "data-icon",
      "solar:copy-linear",
    );
    expect(vi.getTimerCount()).toBe(0);

    view.unmount();
    await act(async () => {
      second.resolve();
      await second.promise;
    });
    expect(screen.queryByTestId("copy-icon")).not.toBeInTheDocument();
    expect(snackbar.enqueueSnackbar).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });
});
