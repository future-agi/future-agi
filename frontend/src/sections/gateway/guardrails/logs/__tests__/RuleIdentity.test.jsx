import React from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { enqueueSnackbar } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CopyRuleId } from "../RuleIdentity";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

describe("Copy rule ID feedback", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    userEvent.setup();
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("announces a temporary Copied state on the focused copy control without a toast", async () => {
    const write = vi.spyOn(navigator.clipboard, "writeText");
    const openRequest = vi.fn();
    render(
      <div role="presentation" onClick={openRequest}>
        <CopyRuleId id="pii-detection" touch />
      </div>,
    );
    const copy = screen.getByRole("button", { name: "Copy rule ID" });
    act(() => copy.focus());
    await act(async () => fireEvent.click(copy));

    expect(write).toHaveBeenCalledWith("pii-detection");
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(openRequest).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Copied" })).toBe(copy);
    expect(copy).toHaveFocus();
    expect(screen.getByRole("status")).toHaveAttribute("aria-live", "polite");
    expect(screen.getByRole("status")).toHaveTextContent("Copied");

    act(() => vi.advanceTimersByTime(2000));
    expect(screen.getByRole("button", { name: "Copy rule ID" })).toBe(copy);
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("keeps the latest Copied feedback for two seconds when an earlier copy rejects", async () => {
    let rejectFirst;
    const firstWrite = new Promise((_, reject) => {
      rejectFirst = reject;
    });
    const write = vi
      .spyOn(navigator.clipboard, "writeText")
      .mockImplementationOnce(() => firstWrite)
      .mockResolvedValueOnce(undefined);
    render(<CopyRuleId id="pii-detection" touch />);
    const copy = screen.getByRole("button", { name: "Copy rule ID" });
    const status = screen.getByRole("status");
    const findCheck = () =>
      copy.querySelector(".svg-color:not([data-gateway-icon])");

    fireEvent.click(copy);
    await act(async () => fireEvent.click(copy));
    expect(write).toHaveBeenCalledTimes(2);
    expect(status).toHaveTextContent(/^Copied$/);
    expect(findCheck()).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(1000));
    await act(async () =>
      rejectFirst(new Error("Earlier clipboard write denied")),
    );
    expect(status).toHaveTextContent(/^Copied$/);
    expect(screen.getByRole("button", { name: "Copied" })).toBe(copy);
    expect(findCheck()).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(999));
    expect(status).toHaveTextContent(/^Copied$/);
    expect(findCheck()).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(1));
    expect(status).toBeEmptyDOMElement();
    expect(screen.getByRole("button", { name: "Copy rule ID" })).toBe(copy);
    expect(findCheck()).not.toBeInTheDocument();
  });

  it("announces a clipboard rejection without showing success or a toast", async () => {
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(
      new Error("Clipboard denied"),
    );
    render(<CopyRuleId id="pii-detection" />);
    const copy = screen.getByRole("button", { name: "Copy rule ID" });
    act(() => copy.focus());
    await act(async () => fireEvent.click(copy));

    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Copied" })).toBeNull();
    const fallback = screen.getByRole("dialog", { name: "Copy reference" });
    const error = within(fallback).getByRole("alert");
    expect(error).toHaveTextContent(
      "Couldn't copy. Select the reference below and copy it.",
    );
    expect(error).toBeVisible();
    expect(within(fallback).getByRole("textbox")).toHaveFocus();

    act(() =>
      fireEvent.keyDown(within(fallback).getByRole("textbox"), {
        key: "Escape",
      }),
    );
    act(() => vi.runAllTimers());
    expect(fallback).not.toBeInTheDocument();
    expect(copy).toHaveFocus();
  });
});
