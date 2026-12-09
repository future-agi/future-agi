import React from "react";
import {
  act,
  cleanup,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import SnackbarProvider from "../snackbar-provider";

vi.mock("notistack", async () => {
  const actual = await vi.importActual("notistack");
  return {
    ...actual,
    get enqueueSnackbar() {
      return (actual.default ?? actual).enqueueSnackbar;
    },
  };
});
vi.mock("../../settings", () => ({
  useSettingsContext: () => ({ themeDirection: "ltr" }),
}));
vi.mock("../../iconify", () => ({ default: () => null }));

const theme = createTheme({ palette: { border: { default: "#ddd" } } });
const UNDO_MESSAGE = "#2 is the baseline for this view";

const rect = (left, top, right, bottom) =>
  new DOMRect(left, top, right - left, bottom - top);

function addLayer(markup) {
  const root = document.createElement("div");
  root.dataset.fixture = "";
  root.innerHTML = markup;
  document.body.append(root);
  return root;
}

function renderProvider() {
  render(
    <ThemeProvider theme={theme}>
      <SnackbarProvider autoHideDuration={null}>
        <span>Compare page</span>
      </SnackbarProvider>
    </ThemeProvider>,
  );
}

function showUndoToast() {
  act(() => {
    enqueueSnackbar(UNDO_MESSAGE, {
      action: () => <button type="button">Undo</button>,
    });
  });
}

const stack = () => document.querySelector(".fa-toasts-phone");
const control = (name) => screen.getByText(name, { exact: true });

async function tapTargetsStayClear(...targets) {
  await waitFor(() => {
    const toast = stack().getBoundingClientRect();
    for (const target of targets) {
      const { left, top, right, bottom } = target.getBoundingClientRect();
      const overlaps =
        toast.top < bottom &&
        toast.bottom > top &&
        toast.left < right &&
        toast.right > left;
      expect(
        overlaps,
        `notification overlaps ${target.textContent.trim()}`,
      ).toBe(false);
    }
  });
}

beforeEach(() => {
  vi.stubGlobal("innerWidth", 390);
  vi.stubGlobal("innerHeight", 844);

  const nativeRect = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function () {
      if (this.dataset.box)
        return rect(...this.dataset.box.split(" ").map(Number));
      if (this === stack()) {
        const y =
          parseFloat(this.style.getPropertyValue("--fa-toast-phone-top")) || 56;
        let height = 57;
        const wrapper = this.querySelector(".notistack-CollapseWrapper");
        if (wrapper && parseFloat(getComputedStyle(wrapper).paddingTop) === 0)
          height -= 8;
        return rect(16, y, 374, y + height);
      }
      return nativeRect.call(this);
    },
  );
});

afterEach(() => {
  cleanup();
  document.querySelectorAll("[data-fixture]").forEach((root) => root.remove());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("phone undo toast clearance with an open result drawer", () => {
  it("keeps the phone undo toast clear of result drawer controls when grid controls sit behind the sheet", async () => {
    const behindRows = Array.from(
      { length: 10 },
      (_, i) =>
        `<button data-box="16 ${196 + i * 60} 374 ${252 + i * 60}">Behind row ${i + 1}</button>`,
    ).join("");
    addLayer(`
      <header>
        <button data-box="0 0 48 48">Open navigation</button>
      </header>
      <button data-box="16 56 80 96">Back</button>
      ${behindRows}
      <div data-testid="result-drawer-overlay" data-fa-overlay-panel="" data-box="0 100 390 844">
        <div data-testid="row-panel-sheet" data-box="0 100 390 844">
          <button data-box="342 108 378 148">Close</button>
          <button role="tab" data-box="16 156 110 196">Compare</button>
          <button role="tab" data-box="116 156 210 196">Trajectory</button>
          <button data-box="16 792 220 832">Test a fix from here</button>
        </div>
      </div>`);

    renderProvider();
    showUndoToast();

    await tapTargetsStayClear(
      control("Back"),
      control("Close"),
      control("Compare"),
      control("Trajectory"),
      control("Test a fix from here"),
    );
  });

  it("uses the free band under Close when a full-screen row panel sheet covers the app header", async () => {
    addLayer(`
      <header>
        <button data-box="0 0 48 48">Open navigation</button>
      </header>
      <div data-testid="row-panel-sheet" data-box="0 0 390 844">
        <button data-box="342 8 378 40">Close</button>
        <button data-box="16 98 374 836">Drawer action</button>
      </div>`);

    renderProvider();
    showUndoToast();

    await tapTargetsStayClear(control("Close"), control("Drawer action"));
  });
});
