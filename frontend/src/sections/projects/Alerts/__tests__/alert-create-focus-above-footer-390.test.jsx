import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import CreateAlertsDrawer from "../components/CreateAlertsDrawer";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/common/CellMarkdown", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("../components/AlertsChart", () => ({ default: () => null }));
vi.mock("src/sections/projects/LLMTracing/TracingControls", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// A measured phone layout for jsdom, which has none of its own: a 390x600
// drawer whose paper never scrolls. The header (title and step tabs) is 140px
// tall and the footer 72px; the step scrollport fills the space between them.
// Every control in the scrollport is a 40px row, 56px below the one before
// it, and moves with the scrollport's scrollTop. A control's box is its MUI
// input or button root. A Tab-focused control must end up fully inside the
// scrollport with an 8px gutter at either edge (SPEC §3 d, L-27).
const VIEW_HEIGHT = 600;
const HEADER_HEIGHT = 140;
const FOOTER_HEIGHT = 72;
const FOOTER_TOP = VIEW_HEIGHT - FOOTER_HEIGHT;
const GUTTER = 8;
const ROW = 56;
const CONTROL_HEIGHT = 40;
// More step controls than fit in the scrollport without scrolling.
const OVERFLOW = Math.ceil((FOOTER_TOP - HEADER_HEIGHT) / ROW);
const FOCUSABLE =
  'input:not([type="hidden"]):not([disabled]), button:not([disabled]), textarea, select, a[href], [tabindex]:not([tabindex="-1"])';

const controlBox = (element) =>
  element.closest(".MuiInputBase-root, .MuiButtonBase-root") ?? element;

const rect = (top, height) => ({
  top,
  bottom: top + height,
  left: 0,
  right: 390,
  width: 390,
  height,
  x: 0,
  y: top,
  toJSON: () => ({}),
});

let layout;

const installLayout = () => {
  const paper = document.querySelector(".MuiDrawer-paper");
  const scrollport = paper.querySelector("[data-alert-step-scrollport]");
  if (!scrollport) {
    throw new Error("The phone drawer has no step scrollport to reveal into");
  }
  const header = paper.firstElementChild.firstElementChild;
  const footer = paper.querySelector("footer");
  let scrollTop = 0;
  Object.defineProperty(scrollport, "scrollTop", {
    configurable: true,
    get: () => scrollTop,
    set: (value) => {
      scrollTop = Math.max(0, value);
    },
  });
  // Any write to the paper's scrollTop is a failure: the paper must not move.
  const paperWrites = [];
  Object.defineProperty(paper, "scrollTop", {
    configurable: true,
    get: () => 0,
    set: (value) => {
      paperWrites.push(value);
    },
  });
  layout = { paper, scrollport, header, footer, paperWrites };
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
    function boundingRect() {
      if (this === paper) return rect(0, VIEW_HEIGHT);
      if (this === scrollport) {
        return rect(HEADER_HEIGHT, FOOTER_TOP - HEADER_HEIGHT);
      }
      if (this === header || header.contains(this)) {
        return this === header ? rect(0, HEADER_HEIGHT) : rect(16, 32);
      }
      if (this === footer || footer.contains(this)) {
        return this === footer
          ? rect(FOOTER_TOP, FOOTER_HEIGHT)
          : rect(FOOTER_TOP + 8, CONTROL_HEIGHT);
      }
      const rows = [];
      scrollport.querySelectorAll(FOCUSABLE).forEach((element) => {
        const box = controlBox(element);
        if (!rows.includes(box)) rows.push(box);
      });
      const index = rows.indexOf(controlBox(this));
      if (index === -1) return rect(HEADER_HEIGHT - scrollTop, 0);
      return rect(HEADER_HEIGHT + 16 + index * ROW - scrollTop, CONTROL_HEIGHT);
    },
  );
};

const describeControl = (element) =>
  (element.type === "radio" && element.value) ||
  element.getAttribute("aria-label") ||
  element.getAttribute("name") ||
  element.textContent.trim().slice(0, 40) ||
  element.tagName;

const hiddenControls = [];
const misaligned = [];

// Record a focused step control whose box is not fully inside the scrollport
// with the 8px gutter at both edges.
const checkFocused = () => {
  const active = document.activeElement;
  const box = controlBox(active).getBoundingClientRect();
  if (box.bottom > FOOTER_TOP - GUTTER || box.top < HEADER_HEIGHT + GUTTER) {
    hiddenControls.push(
      `${describeControl(active)} at ${box.top}..${box.bottom} (scrollTop ${layout.scrollport.scrollTop})`,
    );
  }
  return box;
};

// Walk the drawer with Tab (from the top) or Shift+Tab (from the last footer
// action) until focus leaves the drawer or comes round again, checking every
// control in the step scrollport. When a press moved the scrollport, the
// control must sit exactly on the gutter edge it came in from: the bottom
// edge going forward and the top edge going back.
const walkFocus = async (user, { shift = false } = {}) => {
  const { paper, scrollport, footer } = layout;
  const actions = footer.querySelectorAll("button");
  const start = shift ? actions[actions.length - 1] : paper;
  start.focus();
  const seen = [start];
  let content = 0;
  let reveals = 0;
  let footerReached = shift;
  for (let press = 0; press < 200; press += 1) {
    const before = scrollport.scrollTop;
    await user.keyboard(shift ? "{Shift>}{Tab}{/Shift}" : "{Tab}");
    const active = document.activeElement;
    if (seen.includes(active) || !paper.contains(active)) break;
    seen.push(active);
    if (footer.contains(active)) {
      footerReached = true;
    } else if (scrollport.contains(active) && active !== scrollport) {
      content += 1;
      const box = checkFocused();
      if (scrollport.scrollTop !== before) {
        reveals += 1;
        const forward = scrollport.scrollTop > before;
        const edge = forward ? box.bottom : box.top;
        const expected = forward ? FOOTER_TOP - GUTTER : HEADER_HEIGHT + GUTTER;
        if (edge !== expected) {
          misaligned.push(
            `${describeControl(active)} ${forward ? "bottom" : "top"} ${edge}, expected ${expected}`,
          );
        }
      }
    }
  }
  return { content, footerReached, reveals };
};

const expectEveryFocusedControlInView = async (user, minimum) => {
  const forward = await walkFocus(user);
  expect(forward.content).toBeGreaterThanOrEqual(minimum);
  expect(forward.footerReached).toBe(true);
  const backward = await walkFocus(user, { shift: true });
  expect(backward.content).toBe(forward.content);
  expect(
    hiddenControls,
    "These controls were left outside the scrollport gutter",
  ).toEqual([]);
  expect(misaligned, "A reveal missed the 8px gutter edge").toEqual([]);
  expect(layout.paperWrites, "The paper must never scroll").toEqual([]);
  return { forward, backward };
};

let queryClient;

const renderPhoneDrawer = (state = {}) => {
  window.matchMedia.mockImplementation((query) => ({
    matches: /max-width:\s*599\.95px/.test(query),
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  useAlertStore.setState({
    mainPage: true,
    selectedProject: "project-1",
    alertType: "count_of_errors",
    ...state,
  });
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <CreateAlertsDrawer open />
    </QueryClientProvider>,
  );
};

// The steps load lazily; allow for a slow, busy test runner.
const LOAD_TIMEOUT = 30000;
const TEST_TIMEOUT = 90000;

const findAction = (name) =>
  screen.findByRole("button", { name }, { timeout: LOAD_TIMEOUT });

beforeEach(() => {
  resetAlertStoreState();
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  vi.spyOn(axios, "post").mockResolvedValue({ data: { result: [] } });
});

afterEach(() => {
  cleanup();
  queryClient.clear();
  resetAlertStoreState();
  window.matchMedia.mockReset();
  vi.restoreAllMocks();
  layout = undefined;
  hiddenControls.length = 0;
  misaligned.length = 0;
});

describe("Alert wizard Tab reveal inside the step scrollport at 390 wide (sticky-bar reveal file)", () => {
  it(
    "reveals each alert type choice inside the scrollport gutter",
    async () => {
      const user = userEvent.setup();
      renderPhoneDrawer();
      await findAction("Next");
      installLayout();
      // The alert types are one radio group: one Tab stop, then arrow keys.
      await expectEveryFocusedControlInView(user, 1);
      const radios = screen.getAllByRole("radio");
      expect(radios.length).toBeGreaterThan(OVERFLOW);
      radios[0].focus();
      for (let step = 1; step < radios.length; step += 1) {
        await user.keyboard("{ArrowDown}");
        expect(document.activeElement).toBe(radios[step]);
        checkFocused();
      }
      for (let step = radios.length - 2; step >= 0; step -= 1) {
        await user.keyboard("{ArrowUp}");
        expect(document.activeElement).toBe(radios[step]);
        checkFocused();
      }
      expect(
        hiddenControls,
        "Arrow keys left these types outside the gutter",
      ).toEqual([]);
      expect(layout.paperWrites).toEqual([]);
    },
    TEST_TIMEOUT,
  );

  it(
    "reveals each Step 2 field with Tab and Shift+Tab on the 8px gutter",
    async () => {
      const user = userEvent.setup();
      renderPhoneDrawer();
      fireEvent.click(await findAction("Next"));
      await findAction("Create Alert");
      installLayout();
      const { forward, backward } = await expectEveryFocusedControlInView(
        user,
        OVERFLOW,
      );
      // The step is taller than the scrollport, so both directions scrolled.
      expect(forward.reveals).toBeGreaterThan(0);
      expect(backward.reveals).toBeGreaterThan(0);
    },
    TEST_TIMEOUT,
  );

  it(
    "reveals each field of an alert being edited on the 8px gutter",
    async () => {
      const user = userEvent.setup();
      renderPhoneDrawer({ openSheetView: "alert-1" });
      await findAction("Update Alert");
      installLayout();
      const { forward } = await expectEveryFocusedControlInView(user, OVERFLOW);
      expect(forward.reveals).toBeGreaterThan(0);
    },
    TEST_TIMEOUT,
  );

  it(
    "leaves the scrollport alone when a pointer press focuses a field",
    async () => {
      renderPhoneDrawer();
      fireEvent.click(await findAction("Next"));
      await findAction("Create Alert");
      installLayout();
      const { scrollport } = layout;
      const fields = [];
      scrollport.querySelectorAll(FOCUSABLE).forEach((element) => {
        if (element !== scrollport) fields.push(element);
      });
      // A field below the fold, pressed with a pointer.
      const target = fields[OVERFLOW + 1];
      expect(target).toBeTruthy();
      fireEvent.pointerDown(target);
      target.focus();
      expect(document.activeElement).toBe(target);
      expect(scrollport.scrollTop).toBe(0);
      // The next keyboard move is corrected again.
      fireEvent.keyDown(target, { key: "Tab" });
      fields[OVERFLOW + 2].focus();
      expect(scrollport.scrollTop).toBeGreaterThan(0);
      checkFocused();
      expect(hiddenControls).toEqual([]);
      expect(layout.paperWrites).toEqual([]);
    },
    TEST_TIMEOUT,
  );
});
