import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { getStorage, setStorage } from "src/hooks/use-local-storage";
import HubAutoRefresh from "../HubAutoRefresh";

const toasts = vi.hoisted(() => vi.fn());
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toasts,
}));

beforeEach(() => {
  toasts.mockReset();
  globalThis.localStorage?.removeItem?.("autoRefresh");
});

describe("the hub's Auto refresh switch", () => {
  it("turns Observe's auto refresh on and off, says so each time, and tells this tab", () => {
    const heard = vi.fn();
    window.addEventListener("storage", heard);
    render(<HubAutoRefresh />);
    const toggle = screen.getByRole("switch", { name: "Auto refresh (10s)" });
    expect(toggle).not.toBeChecked();
    fireEvent.click(toggle);
    expect(toggle).toBeChecked();
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(getStorage("autoRefresh")).toBe(true);
    expect(toasts).toHaveBeenLastCalledWith(
      "Auto refresh on. Topic counts update every 10 seconds.",
      expect.anything(),
    );
    expect(heard).toHaveBeenCalled();
    window.removeEventListener("storage", heard);

    fireEvent.click(toggle);
    expect(getStorage("autoRefresh")).toBe(false);
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(toasts).toHaveBeenCalledTimes(2);
    expect(toasts).toHaveBeenLastCalledWith(
      "Auto refresh off",
      expect.anything(),
    );
  });

  it("follows a change made on an Observe page", () => {
    render(<HubAutoRefresh />);
    const toggle = screen.getByRole("switch", { name: "Auto refresh (10s)" });
    setStorage("autoRefresh", true);
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: "autoRefresh" }));
    });
    expect(toggle).toBeChecked();
  });
});
