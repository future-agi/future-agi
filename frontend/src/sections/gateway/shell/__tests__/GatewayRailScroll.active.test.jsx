import React from "react";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import GatewayRail from "../GatewayRail";
import GatewayRailScroll from "../GatewayRailScroll";
import { gatewayRailGroups } from "../gateway-rail";

const groups = gatewayRailGroups({ integrations: true });
const pathOf = (title) =>
  groups.flatMap((g) => g.items).find((item) => item.title === title).path;

// Element.scrollIntoView also moves the browser's Tab starting point to the
// element (Chromium), so the first Tab after load skipped the skip link and
// both switchers and landed on the item after the current one. The rail
// scrolls itself instead: record any scrollIntoView call, and lay the items
// out in a 400 px rail with 40 px rows.
let calls;
let saved;
let savedRect;
const ROW = 40;
const RAIL = 400;
beforeEach(() => {
  calls = [];
  saved = Element.prototype.scrollIntoView;
  savedRect = Element.prototype.getBoundingClientRect;
  Element.prototype.scrollIntoView = function scrollIntoView(options) {
    calls.push({ el: this, options });
  };
  Element.prototype.getBoundingClientRect = function rect() {
    const scroller = this.closest?.("[data-rail-scroller]");
    if (scroller === this) return new DOMRect(0, 0, 200, RAIL);
    if (scroller && this.matches("a[href]")) {
      const links = Array.from(scroller.querySelectorAll("a[href]"));
      const top = links.indexOf(this) * ROW - scroller.scrollTop;
      return new DOMRect(0, top, 200, 32);
    }
    return new DOMRect(0, 0, 0, 0);
  };
});
afterEach(() => {
  cleanup();
  Element.prototype.scrollIntoView = saved;
  Element.prototype.getBoundingClientRect = savedRect;
});

let navigate;
function Navigator() {
  navigate = useNavigate();
  return null;
}

function renderRailAt(path) {
  return render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <MemoryRouter initialEntries={[path]}>
        <Navigator />
        <GatewayRailScroll>
          <GatewayRail groups={groups} />
        </GatewayRailScroll>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

const current = (container) => container.querySelector("[aria-current='page']");

// At 1024x768 and 1280x800 the rail scrolls, but on
// Webhooks or Gateway settings the highlighted item sat below the fold, so
// the person could not see where they were. The rail brings the current
// page's item into view on load and on every route change.
const scroller = (container) => container.querySelector("[data-rail-scroller]");
const visible = (container, el) => {
  const box = scroller(container).getBoundingClientRect();
  const rect = el.getBoundingClientRect();
  return rect.top >= box.top && rect.bottom <= box.bottom;
};

describe("GatewayRail keeps the current page in view (layout)", () => {
  it("scrolls the rail to the current page's item when it mounts, without scrollIntoView", () => {
    const { container } = renderRailAt(pathOf("Webhooks"));
    const active = current(container);
    expect(active).toHaveTextContent("Webhooks");
    expect(scroller(container).scrollTop).toBeGreaterThan(0);
    expect(visible(container, active)).toBe(true);
    // Clear of the 40 px fade and chevron at the bottom.
    expect(
      scroller(container).getBoundingClientRect().bottom -
        active.getBoundingClientRect().bottom,
    ).toBeGreaterThanOrEqual(48);
    expect(calls).toEqual([]);
  });

  it("leaves the rail where it is when the current item is already in view", () => {
    const { container } = renderRailAt(pathOf("Overview"));
    expect(scroller(container).scrollTop).toBe(0);
    expect(calls).toEqual([]);
  });

  it("scrolls to the new page's item when the route changes", async () => {
    const { container } = renderRailAt(pathOf("Overview"));
    act(() => navigate(pathOf("Gateway settings")));
    const active = current(container);
    expect(active).toHaveTextContent("Gateway settings");
    await waitFor(() => expect(visible(container, active)).toBe(true));
    expect(scroller(container).scrollTop).toBeGreaterThan(0);
    expect(calls).toEqual([]);
  });

  it("scrolls back up to an item above the view", async () => {
    const { container } = renderRailAt(pathOf("Gateway settings"));
    expect(scroller(container).scrollTop).toBeGreaterThan(0);
    act(() => navigate(pathOf("Overview")));
    await waitFor(() => expect(scroller(container).scrollTop).toBe(0));
    expect(calls).toEqual([]);
  });
});
