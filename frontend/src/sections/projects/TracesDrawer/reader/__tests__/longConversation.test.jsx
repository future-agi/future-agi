import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import ConversationReader from "src/sections/topics/conversation/ConversationReader";
import { long } from "../../reading/__tests__/conversations";

// The words in a page that has heights: jsdom gives none, so here a turn is
// 300 px high, every other row of the words 30, and the drawer 800.

// It scrolls in real time, and draws a good deal while it does.
vi.setConfig({ testTimeout: 90000 });

const HEIGHT = 800;
let height = HEIGHT;
const talk = () => document.querySelector(".talk");
const turn = (n) => document.querySelector(`#turn-${n}`);
const turns = () => [...document.querySelectorAll(".turn")];
const heightOf = (el) => (el.classList.contains("turn") ? 300 : 30);
const sum = (rows) => rows.reduce((all, el) => all + heightOf(el), 0);
// What scrolls: the words beside the claim, or all of it in one column.
let width = 960;
const isTalk = (el) => Boolean(el.matches?.(width < 900 ? ".sheet" : ".talk"));
let scrolled = 0;

function rectOf(el) {
  const column = el.closest?.(".col");
  if (!column || el === column) return { top: 0, bottom: height };
  const rows = [...column.children];
  const at = rows.findIndex((row) => row.contains(el));
  const top = sum(rows.slice(0, at)) - scrolled;
  return { top, bottom: top + heightOf(rows[at]) };
}

const before = new Map();
const define = (name, how) => {
  before.set(name, Object.getOwnPropertyDescriptor(Element.prototype, name));
  Object.defineProperty(Element.prototype, name, {
    configurable: true,
    ...how,
  });
};

beforeEach(() => {
  scrolled = 0;
  height = HEIGHT;
  width = 960;
  const all = () => sum([...document.querySelector(".col").children]);
  define("clientWidth", {
    get() {
      return this.matches?.(".reader") ? width : 0;
    },
  });
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
    function rect() {
      return { left: 0, right: 0, width: 0, height: 0, ...rectOf(this) };
    },
  );
  define("clientHeight", {
    get() {
      return isTalk(this) || this.matches?.(".reader") ? height : 0;
    },
  });
  define("scrollHeight", {
    get() {
      return isTalk(this) ? all() : 0;
    },
  });
  define("scrollTop", {
    get() {
      return isTalk(this) ? scrolled : 0;
    },
    set(value) {
      if (isTalk(this)) {
        scrolled = Math.max(0, Math.min(value, all() - height));
      }
    },
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  before.forEach((was, name) => {
    if (was) Object.defineProperty(Element.prototype, name, was);
    else delete Element.prototype[name];
  });
});

// Until a scroll counts as at rest, and then until no more turns come or go
// for a few frames, however slow the machine is.
const rest = (ms = 400) =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
    let was = "";
    for (let still = 0; still < 4; still += 1) {
      await new Promise((resolve) => requestAnimationFrame(resolve));
      const drawn = turns()
        .map((el) => el.dataset.x)
        .join();
      if (drawn !== was) still = -1;
      was = drawn;
    }
  });
const scrollBy = async (by) => {
  talk().scrollTop += by;
  fireEvent.scroll(talk());
  await rest(260);
};
const at = (y) => turns().find((el) => rectOf(el).bottom > y);
const runsInSight = () =>
  [...document.querySelectorAll(".run")].filter(
    (el) => rectOf(el).bottom > 0 && rectOf(el).top < HEIGHT,
  ).length;

const ui = (id, data) => (
  <MemoryRouter>
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <ConversationReader
        id={id}
        status="ready"
        data={data}
        opened={new Set()}
        actions={[]}
        more={[]}
        onOpen={() => {}}
        onOpened={() => {}}
        onClose={() => {}}
        onRetry={() => {}}
      />
    </ThemeProvider>
  </MemoryRouter>
);
const button = (name) => screen.getByRole("button", { name });
const press = (name) => fireEvent.click(button(name), { detail: 1 });

describe("a drawer that changes its size", () => {
  // Gives the drawer another size: `resize(height, width)`.
  const drawer = () => {
    const seen = [];
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(tell) {
          this.tell = tell;
        }

        observe(el) {
          seen.push([el, this.tell]);
        }

        disconnect() {}
      },
    );
    return async (to, wide = 960) => {
      height = to;
      width = wide;
      const contentRect = { width, height };
      act(() =>
        seen
          .filter(([el]) => el.matches(".reader") && el.isConnected)
          .forEach(([, tell]) => tell([{ contentRect }])),
      );
      await rest(50);
    };
  };

  it("stays at the turn being read when two columns become one, and back", async () => {
    const resize = drawer();
    render(ui("a", long(12, 2)));
    await resize(HEIGHT);
    fireEvent.click(button(/^Turn 8:/), { detail: 1 });
    await rest(50);
    expect(rectOf(turn(8)).top).toBe(14);
    // A third of it has gone by.
    await scrollBy(114);
    scrolled = 0;
    await resize(HEIGHT, 600);
    const now = () => document.querySelector("[aria-current]").dataset.go;
    expect(now()).toBe("8");
    // Under the bars of one column, less that third.
    expect(rectOf(turn(8)).top).toBe(100 - 114);
    scrolled = 0;
    await resize(HEIGHT);
    expect(now()).toBe("8");
    expect(rectOf(turn(8)).top).toBe(14 - 114);
  });

  it("opens anew in the other layout while nobody has read on", async () => {
    const resize = drawer();
    render(ui("a", long(12, 4)));
    await resize(HEIGHT);
    await resize(HEIGHT, 600);
    expect(scrolled).toBe(0);
    await resize(HEIGHT);
    expect(rectOf(turn(4)).top).toBe(216 - 48);
  });

  it("puts the break in its place again, until somebody scrolls", async () => {
    const resize = drawer();
    render(ui("a", long(6, 3)));
    await resize(HEIGHT);
    // A quarter of the way down, below the bar of 48 px.
    expect(rectOf(turn(3)).top).toBe(216 - 48);
    await resize(700);
    expect(rectOf(turn(3)).top).toBe(189 - 48);
    await scrollBy(200);
    await resize(HEIGHT);
    expect(rectOf(turn(3)).top).toBe(189 - 48 - 200);
  });
});

describe("every reply of five hundred turns", () => {
  it("opens around the turn being read, which stands still", async () => {
    render(ui("a", long(500, 253)));
    const { top } = rectOf(turn(253));
    press("Show replies");
    expect(turn(253).querySelector(".reply.open")).not.toBeNull();
    expect(turn(254).querySelector(".reply.open")).not.toBeNull();
    expect(turns().length).toBeLessThan(30);
    expect(rectOf(turn(253)).top).toBe(top);
    expect(button("Fold replies")).toBeVisible();
    // The next ones are there before one gets to them, on both sides.
    await rest();
    expect(turn(249)).not.toBeNull();
    expect(turn(258)).not.toBeNull();
    expect(rectOf(turn(253)).top).toBe(top);
    expect(runsInSight()).toBe(0);
    press("Fold replies");
    expect(document.querySelectorAll(".reply.open")).toHaveLength(1);
    expect(rectOf(turn(253)).top).toBe(top);
    expect(button(/turns between/)).toHaveTextContent("Show 20");
  });

  it("brings turns in as one scrolls, moves none in sight and lets far ones go", async () => {
    render(ui("a", long(500, 253)));
    press("Show replies");
    await rest();
    const go = async (by, times) => {
      for (let k = 0; k < times; k += 1) {
        const middle = at(HEIGHT / 2);
        const { top } = rectOf(middle);
        await scrollBy(by);
        expect(rectOf(middle).top).toBe(top - by);
        expect(middle.querySelector(".reply.open")).not.toBeNull();
        expect(runsInSight()).toBe(0);
        expect(turns().length).toBeLessThan(45);
      }
    };
    await go(750, 8);
    expect(Number(at(60).dataset.x)).toBeGreaterThan(270);
    expect(turn(258)).toBeNull();
    // The turn that broke stays, and with it the button for all replies.
    expect(turn(253)).not.toBeNull();
    await go(-750, 12);
    expect(Number(at(60).dataset.x)).toBeLessThan(245);
    expect(turn(270)).toBeNull();
    expect(button("Fold replies")).toBeVisible();
  });

  it("goes to either end in one step, though the way there is not drawn", async () => {
    render(ui("a", long(500, 253)));
    press("Show replies");
    await rest();
    // `false`: the key was taken.
    expect(fireEvent.keyDown(talk(), { key: "End" })).toBe(false);
    fireEvent.scroll(talk());
    await rest();
    expect(rectOf(turn(500)).bottom).toBeLessThanOrEqual(HEIGHT);
    expect(turn(495)).not.toBeNull();
    expect(runsInSight()).toBe(0);
    const up = { key: "ArrowUp", metaKey: true };
    expect(fireEvent.keyDown(talk(), up)).toBe(false);
    fireEvent.scroll(talk());
    await rest();
    expect(rectOf(turn(1)).top).toBe(0);
    expect(turn(6)).not.toBeNull();
    // Where all is drawn the browser goes there by itself.
    press("Fold replies");
    expect(fireEvent.keyDown(talk(), { key: "End" })).toBe(true);
  });

  it("gives whoever stands on the line of the next turns the first of them", async () => {
    render(ui("a", long(500, 253)));
    button(/later turns/).focus();
    fireEvent.click(button("Show replies"));
    await rest();
    expect(document.activeElement).toHaveAttribute("data-x", "257");
  });

  it("draws fewer of them on coming back, at the same place", async () => {
    const first = long(500, 253);
    const { rerender } = render(ui("a", first));
    for (let k = 0; k < 3; k += 1) press(/later turns/);
    expect(turns().length).toBeGreaterThan(80);
    await scrollBy(12000);
    const was = at(60);
    const { top } = rectOf(was);
    rerender(ui("b", long(3, 1)));
    await rest(50);
    expect(turns()).toHaveLength(3);
    rerender(ui("a", first));
    await rest(50);
    expect(turns().length).toBeLessThan(30);
    expect(rectOf(turn(was.dataset.x)).top).toBe(top);
  });
});
