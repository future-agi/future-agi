import React from "react";
import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import { readingOver } from "../../reading/readingModel";
import { long, talkOf } from "../../reading/__tests__/conversations";
import { stillAt } from "../useReaderPlace";
import { Talk, Themed } from "./Talk";

// The words in a page that has heights: jsdom gives none, so here a turn is
// 300 px high, every other row of the words 30, and the screen 800.

// It scrolls in real time, and draws a good deal while it does.
vi.setConfig({ testTimeout: 90000 });

const HEIGHT = 800;
let height = HEIGHT;
const STILL = stillAt(HEIGHT);
const column = () => document.querySelector(".col");
const talk = () => document.querySelector(scrolls);
const turn = (n) => document.querySelector(`#turn-${n}`);
const turns = () => [...document.querySelectorAll(".turn")];
let tall = 300;
const heightOf = (el) => (el.classList.contains("turn") ? tall : 30);
const sum = (rows) => rows.reduce((all, el) => all + heightOf(el), 0);
// What scrolls: the words beside the claim, or all of it in one column.
let scrolls = ".talk";
const isTalk = (el) => Boolean(el.matches?.(scrolls));
let scrolled = 0;

const padding = () => parseFloat(column().style.paddingTop) || 0;
function rectOf(el) {
  const col = el.closest?.(".col");
  if (!col || el === col) return { top: 0, bottom: height };
  const rows = [...col.children];
  const at = rows.findIndex((row) => row.contains(el));
  const top = padding() + sum(rows.slice(0, at)) - scrolled;
  return { top, bottom: top + heightOf(rows[at]) };
}
const all = () =>
  Math.max(
    padding() + sum([...column().children]),
    parseFloat(column().style.minHeight) || 0,
  );
const scrollTo = (y) => {
  scrolled = Math.max(0, Math.min(y, all() - height));
};

// A browser holds the first turn in sight still by itself when others come in
// above it, as far as there is something to scroll, and does so before the
// screen can measure anything.
let holds = false;
let held = null;
function lay() {
  if (!holds || !column()) return;
  const placeIn = (el) => rectOf(el).top + scrolled;
  if (held?.el.isConnected) scrollTo(scrolled + placeIn(held.el) - held.at);
  const el = turns().find((one) => rectOf(one).bottom > 0);
  held = el ? { el, at: placeIn(el) } : null;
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
  scrolls = ".talk";
  height = HEIGHT;
  tall = 300;
  holds = false;
  held = null;
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
    function rect() {
      lay();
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
      lay();
      return isTalk(this) ? scrolled : 0;
    },
    set(value) {
      if (!isTalk(this)) return;
      lay();
      scrollTo(value);
      held = null;
      lay();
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

// A conversation of `n` turns that broke in turn `home`, opened there. `read`:
// false has no reading, as one opened by the link to that turn.
const open = async (n, home, kept = {}, wide = true, read = true) => {
  scrolls = wide ? ".talk" : ".sheet";
  const { exchanges, reading } = talkOf(long(n, home));
  const over = read ? readingOver(exchanges, reading) : null;
  const move = {};
  const page = render(
    <Themed>
      <Talk
        wide={wide}
        exchanges={exchanges}
        over={over}
        home={home}
        kept={kept}
        at={move}
      />
    </Themed>,
  );
  await act(async () => {});
  return { move, page };
};

describe("where the words that broke stand", () => {
  it("is the same height in every conversation", async () => {
    for (const [n, home] of [
      [12, 5],
      [500, 253],
    ]) {
      const { page } = await open(n, home);
      expect(rectOf(turn(home)).top).toBe(STILL);
      // Turns that come in above leave it there.
      await rest();
      expect(rectOf(turn(home)).top).toBe(STILL);
      page.unmount();
    }
  });

  it("is that height for the last turn too, with room left under it", async () => {
    await open(12, 12);
    expect(rectOf(turn(12)).top).toBe(STILL);
    await rest();
    expect(turn(8)).not.toBeNull();
    expect(rectOf(turn(12)).top).toBe(STILL);
  });

  it("is the beginning for one that broke at once, with nothing above it", async () => {
    await open(12, 1);
    expect(scrolled).toBe(0);
    expect(column().style.paddingTop).toBe("");
  });

  it("follows the screen's size until somebody scrolls", async () => {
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
    const resize = async (to) => {
      height = to;
      const contentRect = { width: 960, height };
      act(() =>
        seen
          .filter(([el]) => el.matches(".reader"))
          .forEach(([, tell]) => tell([{ contentRect }])),
      );
      await rest(50);
    };
    await open(12, 6);
    await resize(HEIGHT);
    expect(rectOf(turn(6)).top).toBe(STILL);
    await resize(740);
    expect(stillAt(740)).not.toBe(STILL);
    expect(rectOf(turn(6)).top).toBe(stillAt(740));
    await scrollBy(200);
    await resize(HEIGHT);
    expect(rectOf(turn(6)).top).toBe(stillAt(740) - 200);
  });
});

describe("five hundred turns", () => {
  it("open around the turn being read, which stands still", async () => {
    const { move } = await open(500, 253);
    act(() => move.toggleAll());
    expect(turn(253).querySelector(".reply.open")).not.toBeNull();
    expect(turn(254).querySelector(".reply.open")).not.toBeNull();
    expect(turns().length).toBeLessThan(30);
    expect(rectOf(turn(253)).top).toBe(STILL);
    // The next ones are there before one gets to them, on both sides.
    await rest();
    expect(turn(249)).not.toBeNull();
    expect(turn(258)).not.toBeNull();
    expect(rectOf(turn(253)).top).toBe(STILL);
    expect(runsInSight()).toBe(0);
    act(() => move.toggleAll());
    expect(document.querySelectorAll(".reply.open")).toHaveLength(1);
    expect(rectOf(turn(253)).top).toBe(STILL);
  });

  it("come in as one scrolls, move none in sight, and far ones go", async () => {
    await open(500, 253);
    await rest();
    const go = async (by, times) => {
      for (let k = 0; k < times; k += 1) {
        const middle = at(HEIGHT / 2);
        const { top } = rectOf(middle);
        await scrollBy(by);
        expect(rectOf(middle).top).toBe(top - by);
        expect(runsInSight()).toBe(0);
        expect(turns().length).toBeLessThan(45);
      }
    };
    await go(750, 8);
    expect(Number(at(60).dataset.x)).toBeGreaterThan(270);
    expect(turn(258)).toBeNull();
    // The turn it opened on stays.
    expect(turn(253)).not.toBeNull();
    await go(-750, 12);
    expect(Number(at(60).dataset.x)).toBeLessThan(245);
    expect(turn(270)).toBeNull();
  });

  it("have their ends one step away, though the way there is not drawn", async () => {
    const { move } = await open(500, 253);
    await rest();
    // Fewer turns end where the browser goes by itself.
    act(() => expect(move.toEnd(1)).toBe(true));
    fireEvent.scroll(talk());
    await rest();
    expect(rectOf(turn(500)).bottom).toBeLessThanOrEqual(HEIGHT);
    expect(turn(495)).not.toBeNull();
    expect(runsInSight()).toBe(0);
    act(() => expect(move.toEnd(-1)).toBe(true));
    fireEvent.scroll(talk());
    await rest();
    expect(rectOf(turn(1)).top).toBe(0);
    expect(turn(6)).not.toBeNull();
  });

  it("give whoever stands on the line of the next turns the first of them", async () => {
    const { move } = await open(500, 253);
    document.querySelector(".run[data-to='500'] button").focus();
    const next = document.activeElement.closest(".run").dataset.from;
    await act(async () => move.go(Number(next) - 3, undefined, { stay: true }));
    fireEvent.scroll(talk());
    await rest();
    expect(document.activeElement).toHaveAttribute("data-x", next);
  });

  it("are found at the same place when one comes back", async () => {
    const kept = {};
    const { page } = await open(500, 253, kept);
    await rest();
    await scrollBy(4000);
    const was = at(60).dataset.x;
    const { top } = rectOf(turn(was));
    page.unmount();
    scrolled = 0;
    await open(500, 253, kept);
    await rest(50);
    expect(rectOf(turn(was)).top).toBe(top);
  });
});

describe("one column", () => {
  it("opens with the claim in sight, earlier turns in one line until one scrolls", async () => {
    await open(12, 5, {}, false);
    await rest();
    expect(scrolled).toBe(0);
    expect(turn(4)).toBeNull();
    const earlier = document.querySelector(".run[data-to='4']");
    expect(earlier).toHaveTextContent("4 earlier turns");
    // Those after it are there before one gets to them.
    expect(turn(12)).not.toBeNull();
    const { top } = rectOf(turn(5));
    await scrollBy(300);
    await rest();
    // Now they come in, and the turn one reads stays under the eye.
    expect(turn(1)).not.toBeNull();
    expect(rectOf(turn(5)).top).toBe(top - 300);
  });
});

describe("a link to one of the last turns", () => {
  const marked = () =>
    turns()
      .filter((el) => el.dataset.selected === "true")
      .map((el) => Number(el.dataset.x));

  // Short turns, so that what comes after the one asked for does not fill the
  // screen.
  it.each([
    [12, 120, true],
    [12, 120, false],
    [13, 240, true],
    [13, 240, false],
    [14, 120, true],
  ])(
    "marks turn %i of 14, %i px each, until one scrolls on (the browser holds still too: %s)",
    async (home, px, browser) => {
      tall = px;
      holds = browser;
      await open(14, home, {}, true, false);
      await rest();
      // Earlier turns have come in above it.
      expect(turn(home - 5)).not.toBeNull();
      expect(rectOf(turn(home)).top).toBe(STILL);
      expect(marked()).toEqual([home]);
      fireEvent.scroll(talk());
      await rest(50);
      expect(marked()).toEqual([home]);
      await scrollBy(-3 * px);
      expect(marked()).toHaveLength(1);
      expect(marked()[0]).toBeLessThan(home);
    },
  );
});

describe("a short conversation", () => {
  it("never loses a turn from the page, however far one scrolls", async () => {
    await open(24, 12);
    await scrollBy(-6000);
    await rest();
    expect(turns()).toHaveLength(24);
    await scrollBy(9000);
    await rest();
    expect(turns()).toHaveLength(24);
  });
});
