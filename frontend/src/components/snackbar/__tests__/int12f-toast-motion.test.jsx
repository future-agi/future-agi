import React from "react";
import { act, cleanup, render, screen, waitFor } from "src/utils/test-utils";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { afterEach, expect, it, vi } from "vitest";
import SnackbarProvider from "../snackbar-provider";

vi.mock("../../settings", () => ({
  useSettingsContext: () => ({ themeDirection: "ltr" }),
}));
vi.mock("../../iconify", () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each([390, 1440])(
  "a toast at %i px enters and leaves the raised lane in place",
  async (width) => {
    vi.stubGlobal("innerWidth", width);
    render(
      <SnackbarProvider>
        <span>Leaderboards</span>
      </SnackbarProvider>,
    );
    let id;
    act(() => {
      id = enqueueSnackbar("Leaderboard saved", { persist: true });
    });
    const toast = await screen.findByRole("alert");
    const lane = toast.closest(
      width === 390 ? ".fa-toasts-phone" : ".fa-toasts",
    );
    expect(lane).not.toBeNull();
    expect(toast.style.transition).toContain("opacity");
    expect(toast.style.transform).toMatch(/^(none)?$/);

    act(() => closeSnackbar(id));
    await waitFor(() => expect(toast.style.opacity).toBe("0"));
    expect(toast.style.transform).toMatch(/^(none)?$/);
  },
);
