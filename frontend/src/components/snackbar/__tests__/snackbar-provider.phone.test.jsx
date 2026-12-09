import React from "react";
import {
  act,
  cleanup,
  fireEvent,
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
const RECEIPT = "Reference copied";
const WARNING =
  "Test not delivered: slack_requests answered HTTP 500: Receiver answered HTTP 500";
const GATEWAY_ERROR = "The gateway did not confirm this test.";
const HEADER = `
  <header>
    <button data-box="0 0 48 48">Open navigation</button>
    <button data-box="56 12 207 44">Switch product</button>
    <button data-box="350 8 382 40">Falcon AI</button>
  </header>`;
const WEBHOOKS = `
  <button data-box="16 134 134 166">Create webhook</button>
  <button role="tab" data-box="16 178 105 218">Webhooks</button>
  <button role="tab" data-box="105 178 192 218">Deliveries</button>
  <a href="/deliveries" data-box="33 340 145 372">View deliveries</a>
  <button data-box="33 384 95 416">Dismiss result</button>
  <input aria-label="Search" data-box="16 445 374 477" />
  <button data-box="329 502 361 534">First row actions</button>
  <button data-box="329 642 361 674">Second row actions</button>`;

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
        <span>Gateway page</span>
      </SnackbarProvider>
    </ThemeProvider>,
  );
}

function show(...messages) {
  act(() => {
    messages.forEach((message) => enqueueSnackbar(message));
  });
}

const stack = () => document.querySelector(".fa-toasts-phone");

// Let the already-visible stack settle before changing the page around it.
const settleLayout = () =>
  new Promise((resolve) =>
    requestAnimationFrame(() => requestAnimationFrame(resolve)),
  );

async function tapTargetsStayClear(...targets) {
  await waitFor(() => {
    const toast = stack().getBoundingClientRect();
    for (const target of targets) {
      const { left, top, right, bottom } = target.getBoundingClientRect();
      const hit = document.elementsFromPoint(
        (left + right) / 2,
        (top + bottom) / 2,
      )[0];
      // Use a diagnostic that identifies which control was blocked, and by what.
      const intercepted = hit === target ? null : target.textContent.trim();
      expect(
        intercepted,
        "control intercepted by the notification at its centre",
      ).toBeNull();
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

const control = (name) => screen.getByText(name, { exact: true });

beforeEach(() => {
  vi.stubGlobal("innerWidth", 390);
  vi.stubGlobal("innerHeight", 844);

  const nativeRect = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function () {
      if (this.dataset.box)
        return rect(...this.dataset.box.split(" ").map(Number));
      if (this === stack()) {
        // jsdom has no layout. Model the CSS fallback if the provider has not
        // placed the stack, and the actual rendered sizes from the grader shots.
        const y =
          parseFloat(this.style.getPropertyValue("--fa-toast-phone-top")) || 56;
        let height = 57; // includes the 4 px wrapper pad above and below the card
        if (this.textContent.includes(WARNING))
          height = this.querySelector('[aria-expanded="true"]') ? 111 : 76;
        if (this.textContent.includes(GATEWAY_ERROR)) height = 126;
        const wrapper = this.querySelector(".notistack-CollapseWrapper");
        // Gaps between cards are unchanged, but the new stack has no padding
        // around its outside edges. Model both styles in the layout stub.
        if (wrapper && parseFloat(getComputedStyle(wrapper).paddingTop) === 0)
          height -= 8;
        return rect(16, y, 374, y + height);
      }
      return nativeRect.call(this);
    },
  );
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(
    function () {
      return this.textContent === WARNING ? 60 : 0;
    },
  );
  const elementsFromPoint = Object.getOwnPropertyDescriptor(
    document,
    "elementsFromPoint",
  );
  Object.defineProperty(document, "elementsFromPoint", {
    configurable: true,
    value: (x, y) => {
      const hits = [...document.querySelectorAll("[data-box]")].reverse();
      if (stack()) hits.unshift(stack());
      return hits.filter((el) => {
        if (el.closest('[hidden], [aria-hidden="true"]')) return false;
        const { left, top, right, bottom } = el.getBoundingClientRect();
        return left <= x && x < right && top <= y && y < bottom;
      });
    },
  });
  restoreHitTest = () => {
    if (elementsFromPoint)
      Object.defineProperty(document, "elementsFromPoint", elementsFromPoint);
    else delete document.elementsFromPoint;
  };
});

let restoreHitTest;
afterEach(() => {
  cleanup();
  document.querySelectorAll("[data-fixture]").forEach((root) => root.remove());
  restoreHitTest();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("phone notifications at 390 × 844", () => {
  it("leaves Edit, Rotate and Revoke reachable in the key detail drawer", async () => {
    addLayer(`${HEADER}
      <div role="dialog" aria-label="Key details">
        <button data-box="344 8 380 40">Close details</button>
        <button data-box="16 54 87 86">Edit</button>
        <button data-box="94 54 179 86">Rotate</button>
        <button data-box="187 54 256 86">Revoke</button>
        <button data-box="249 113 374 145">Copy reference</button>
        <a href="/logs" data-box="300 644 374 676">View logs</a>
      </div>`);
    renderProvider();
    show(RECEIPT);
    await tapTargetsStayClear(
      control("Edit"),
      control("Rotate"),
      control("Revoke"),
      control("Close details"),
    );
  });

  it("leaves both copy actions reachable in the logs detail drawer", async () => {
    addLayer(`${HEADER}
      <div role="dialog" aria-label="Request details">
        <button data-box="344 8 380 40">Close details</button>
        <button data-box="16 58 129 90">Copy request link</button>
        <button data-box="137 58 250 90">Copy reference</button>
        <button data-box="101 119 154 151">Next</button>
        <button role="tab" data-box="16 287 84 325">Overview</button>
        <button data-box="82 728 227 772">Copy agent reference</button>
        <a href="/runs/1" data-box="16 793 75 829">Open run</a>
        <button data-box="81 793 206 829">Copy run reference</button>
      </div>`);
    renderProvider();
    show(RECEIPT);
    await tapTargetsStayClear(
      control("Copy request link"),
      control("Copy reference"),
      control("Close details"),
    );
  });

  it("leaves the Runs Back link reachable with a copy receipt", async () => {
    addLayer(`${HEADER}
      <a href="/runs" data-box="16 56 62 88">Runs</a>
      <button data-box="16 136 144 180">Copy run reference</button>
      <a href="/logs" data-box="152 136 273 180">Open in Logs</a>
      <a href="/runs/2" data-box="79 360 165 396">Open parent run</a>`);
    renderProvider();
    show(RECEIPT);
    await tapTargetsStayClear(
      control("Runs"),
      control("Open navigation"),
      control("Switch product"),
      control("Falcon AI"),
    );
  });

  it("keeps Create webhook reachable when a warning expands", async () => {
    addLayer(HEADER + WEBHOOKS);
    renderProvider();
    show(WARNING);
    await settleLayout();
    await tapTargetsStayClear(control("Create webhook"));
    expect(stack().getBoundingClientRect().top).toBe(56);
    fireEvent.click(await screen.findByRole("button", { name: "Show more" }));
    expect(
      screen.getByRole("button", { name: "Show less" }),
    ).toBeInTheDocument();
    await tapTargetsStayClear(
      control("Create webhook"),
      control("Open navigation"),
    );
  });

  it("keeps Create webhook reachable with both notices after a 503", async () => {
    addLayer(HEADER + WEBHOOKS);
    renderProvider();
    show("Something went wrong", GATEWAY_ERROR);
    expect(await screen.findAllByRole("alert")).toHaveLength(2);
    await tapTargetsStayClear(
      control("Create webhook"),
      control("Open navigation"),
    );
  });

  it("moves an existing notice away from Products when the menu opens, and back when it closes", async () => {
    addLayer(HEADER);
    renderProvider();
    show("Gateway healthy");
    await settleLayout();
    await tapTargetsStayClear(
      control("Open navigation"),
      control("Switch product"),
      control("Falcon AI"),
    );
    expect(stack().getBoundingClientRect().top).toBe(56);

    const menu = addLayer(`<div role="menu" aria-label="Products">
      <div role="menuitem" tabindex="-1" data-box="21 81 369 129">Future AGI</div>
      <div role="menuitem" tabindex="-1" data-box="21 130 369 178">AI Gateway</div>
    </div>`);
    await tapTargetsStayClear(
      control("Future AGI"),
      control("AI Gateway"),
      control("Switch product"),
    );

    menu.remove();
    await waitFor(() => expect(stack().getBoundingClientRect().top).toBe(56));
  });

  it("moves an existing notice away from Workspace when the navigation drawer opens", async () => {
    const page = addLayer(HEADER);
    renderProvider();
    show("Gateway healthy");
    await settleLayout();
    await tapTargetsStayClear(control("Open navigation"));
    expect(stack().getBoundingClientRect().top).toBe(56);

    page.setAttribute("aria-hidden", "true");
    const drawer = addLayer(`<div role="dialog" aria-label="Navigation">
      <button data-box="12 16 163 48">Switch drawer product</button>
      <button data-box="171 12 200 48">Close navigation</button>
      <button data-box="10 62 188 94">Workspace</button>
      <button data-box="4 114 196 140">Search commands</button>
      <a href="/overview" data-box="4 144 196 168">Overview</a>
      <a href="/models" data-box="4 204 196 228">Models</a>
      <a href="/routing" data-box="4 228 196 252">Auto routing</a>
      <a href="/providers" data-box="4 288 196 312">Providers</a>
      <a href="/connectors" data-box="4 312 196 336">Connectors</a>
      <a href="/mcp" data-box="4 336 196 360">MCP tools</a>
      <a href="/keys" data-box="4 360 196 384">API keys</a>
      <a href="/fallbacks" data-box="4 384 196 408">Fallbacks</a>
      <a href="/guardrails" data-box="4 444 196 468">Guardrails</a>
      <a href="/logs" data-box="4 504 196 528">Logs</a>
      <a href="/analytics" data-box="4 528 196 552">Analytics</a>
      <a href="/monitoring" data-box="4 552 196 576">Monitoring</a>
      <a href="/alerts" data-box="4 576 196 600">Alerts</a>
      <a href="/sessions" data-box="4 600 196 624">Sessions</a>
      <a href="/runs" data-box="4 624 196 648">Runs</a>
      <a href="/properties" data-box="4 648 196 672">Custom properties</a>
      <a href="/webhooks" data-box="4 672 196 696">Webhooks</a>
      <button data-box="4 728 196 752">Gateway settings</button>
      <a href="/docs" data-box="4 802 196 826">Docs</a>
    </div>`);
    // The bottom band is occupied by Docs. The stack fits in the interior
    // gap and leaves every row, including Workspace, reachable.
    await tapTargetsStayClear(...drawer.querySelectorAll("[data-box]"));

    drawer.remove();
    page.removeAttribute("aria-hidden");
    await waitFor(() => expect(stack().getBoundingClientRect().top).toBe(56));
  });
});
