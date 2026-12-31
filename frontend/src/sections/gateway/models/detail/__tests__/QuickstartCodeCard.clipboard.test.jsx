import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import QuickstartCodeCard from "../QuickstartCodeCard";

const COPY_FAILED = "Couldn't copy. Select the code below and copy it.";

const theme = createTheme({ palette: palette("light"), typography });

let clipboardDescriptor;
let execCommandDescriptor;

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

function restoreProperty(target, name, descriptor) {
  if (descriptor) Object.defineProperty(target, name, descriptor);
  else delete target[name];
}

function createDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((onResolve, onReject) => {
    resolve = onResolve;
    reject = onReject;
  });
  return { promise, resolve, reject };
}

// Runs `action`, then lets the copy's promise chain settle.
async function settle(action) {
  await act(async () => {
    action();
    for (let tick = 0; tick < 10; tick += 1) {
      await Promise.resolve();
    }
  });
}

const copyButton = () => screen.getByTestId("quickstart-copy-btn");
const clickCopy = () => settle(() => fireEvent.click(copyButton()));
const advance = (ms) => act(() => vi.advanceTimersByTime(ms));
const shownCode = () =>
  screen.getByTestId("model-quickstart-code").querySelector("pre").textContent;

function renderCard({ strict = false } = {}) {
  const Wrapper = strict ? React.StrictMode : React.Fragment;
  return render(
    <Wrapper>
      <ThemeProvider theme={theme}>
        <QuickstartCodeCard
          row={{ id: "example/model-a" }}
          baseUrl="https://gateway.example.test/v1"
        />
      </ThemeProvider>
    </Wrapper>,
  );
}

function expectNotCopied() {
  expect(copyButton()).toHaveTextContent("Copy code");
  expect(screen.queryByText("Copied!")).toBeNull();
}

describe("QuickstartCodeCard copy feedback", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    clipboardDescriptor = Object.getOwnPropertyDescriptor(
      navigator,
      "clipboard",
    );
    execCommandDescriptor = Object.getOwnPropertyDescriptor(
      document,
      "execCommand",
    );
    setExecCommand(vi.fn(() => false));
  });

  afterEach(() => {
    cleanup();
    restoreProperty(navigator, "clipboard", clipboardDescriptor);
    restoreProperty(document, "execCommand", execCommandDescriptor);
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("shows Copied! only once the clipboard write succeeds", async () => {
    const write = createDeferred();
    const writeText = vi.fn(() => write.promise);
    setClipboard({ writeText });
    renderCard();

    await clickCopy();
    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText).toHaveBeenCalledWith(shownCode());
    expectNotCopied();

    await settle(() => write.resolve());
    expect(copyButton()).toHaveTextContent("Copied!");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(document.execCommand).not.toHaveBeenCalled();

    advance(1599);
    expect(copyButton()).toHaveTextContent("Copied!");
    advance(1);
    expectNotCopied();
  });

  it("copies through the fallback without a Clipboard API", async () => {
    setClipboard(undefined);
    let selected;
    setExecCommand(
      vi.fn(() => {
        selected = document.activeElement.value;
        return true;
      }),
    );
    renderCard();

    await clickCopy();

    expect(document.execCommand).toHaveBeenCalledWith("copy");
    expect(selected).toBe(shownCode());
    expect(copyButton()).toHaveTextContent("Copied!");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("copies through the fallback when the write is refused", async () => {
    setClipboard({
      writeText: vi.fn(() => Promise.reject(new Error("Write denied"))),
    });
    setExecCommand(vi.fn(() => true));
    renderCard();

    await clickCopy();

    expect(document.execCommand).toHaveBeenCalledWith("copy");
    expect(copyButton()).toHaveTextContent("Copied!");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // An unhandled rejection here would also fail the Vitest run.
  it("shows an error, not Copied!, when both copies fail", async () => {
    const writeText = vi.fn(() => Promise.reject(new Error("Write denied")));
    setClipboard({ writeText });
    renderCard();

    await clickCopy();

    expect(writeText).toHaveBeenCalledTimes(1);
    expect(document.execCommand).toHaveBeenCalledWith("copy");
    expectNotCopied();
    expect(screen.getByRole("alert")).toHaveTextContent(COPY_FAILED);

    // The error stays until the next try, which can still succeed.
    advance(5000);
    expect(screen.getByRole("alert")).toHaveTextContent(COPY_FAILED);
    writeText.mockImplementation(() => Promise.resolve());
    await clickCopy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(copyButton()).toHaveTextContent("Copied!");
  });

  it("shows an error when the browser has no way to copy", async () => {
    setClipboard(undefined);
    setExecCommand(undefined);
    renderCard();

    await clickCopy();

    expectNotCopied();
    expect(screen.getByRole("alert")).toHaveTextContent(COPY_FAILED);
  });

  it("clears the reset timer when unmounted while copied", async () => {
    setClipboard({ writeText: vi.fn(() => Promise.resolve()) });
    const logged = vi.spyOn(console, "error").mockImplementation(() => {});
    const view = renderCard();
    const idleTimers = vi.getTimerCount();

    await clickCopy();
    expect(copyButton()).toHaveTextContent("Copied!");
    expect(vi.getTimerCount()).toBe(idleTimers + 1);

    logged.mockClear();
    view.unmount();
    expect(vi.getTimerCount()).toBe(0);
    advance(1600);
    expect(logged).not.toHaveBeenCalled();
  });

  it("starts no timer when unmounted before the copy settles", async () => {
    const write = createDeferred();
    setClipboard({ writeText: vi.fn(() => write.promise) });
    const view = renderCard();

    await clickCopy();
    view.unmount();
    await settle(() => write.resolve());

    expect(vi.getTimerCount()).toBe(0);
  });

  it("restarts the reset timer on a second click", async () => {
    setClipboard({ writeText: vi.fn(() => Promise.resolve()) });
    renderCard();

    await clickCopy();
    advance(1000);
    await clickCopy();
    advance(1000);
    expect(copyButton()).toHaveTextContent("Copied!");
    advance(600);
    expectNotCopied();
  });

  it("ignores an earlier click that settles last", async () => {
    const first = createDeferred();
    setClipboard({
      writeText: vi
        .fn()
        .mockImplementationOnce(() => first.promise)
        .mockImplementationOnce(() => Promise.resolve()),
    });
    renderCard();

    await clickCopy();
    await clickCopy();
    expect(copyButton()).toHaveTextContent("Copied!");

    await settle(() => first.reject(new Error("Write denied")));
    expect(copyButton()).toHaveTextContent("Copied!");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("clears the result when another snippet is chosen", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    setClipboard({ writeText });
    renderCard();

    await clickCopy();
    expect(copyButton()).toHaveTextContent("Copied!");
    await settle(() =>
      fireEvent.click(screen.getByTestId("quickstart-tab-curl")),
    );
    expectNotCopied();

    await clickCopy();
    expect(writeText).toHaveBeenLastCalledWith(shownCode());
    expect(copyButton()).toHaveTextContent("Copied!");
  });

  it("reports the copy under StrictMode effect replay", async () => {
    setClipboard({ writeText: vi.fn(() => Promise.resolve()) });
    renderCard({ strict: true });

    await clickCopy();

    expect(copyButton()).toHaveTextContent("Copied!");
  });
});
