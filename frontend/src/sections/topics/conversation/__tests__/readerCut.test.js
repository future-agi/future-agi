import { afterEach, describe, expect, it, vi } from "vitest";
import { cutMessages, partOf } from "../readerCut";

const LINE = 22;

describe("the part a cut message shows", () => {
  const rows = 5;

  it("is its beginning where the quoted words stand there", () => {
    const eye = { top: 2 * LINE, bottom: 3 * LINE };
    expect(partOf({ full: 20 * LINE, rows, eye })).toEqual({
      from: 0,
      off: false,
    });
  });

  it("is the quoted words, two lines before them and one after", () => {
    const eye = { top: 10 * LINE, bottom: 11 * LINE };
    expect(partOf({ full: 20 * LINE, rows, eye })).toEqual({
      from: 8 * LINE,
      off: true,
    });
    // Long ones take the room there is, from their first line.
    const long = { top: 10 * LINE, bottom: 14 * LINE };
    expect(partOf({ full: 20 * LINE, rows, eye: long }).from).toBe(10 * LINE);
    // At the end nothing is left empty under them.
    const last = { top: 19 * LINE, bottom: 20 * LINE };
    expect(partOf({ full: 20 * LINE, rows, eye: last }).from).toBe(16 * LINE);
    // Where the last line is higher than the others it begins with a whole
    // one all the same.
    expect(partOf({ full: 20 * LINE + 5, rows, eye: last })).toEqual({
      from: 16 * LINE,
      off: true,
      more: 5,
    });
  });

  it("is its end without any, for there one asks; of code its beginning", () => {
    expect(partOf({ full: 20 * LINE, rows })).toEqual({
      from: 16 * LINE,
      off: true,
    });
    expect(partOf({ full: 20 * LINE, rows, head: true }).from).toBe(0);
    expect(partOf({ full: 5 * LINE, rows }).off).toBe(false);
  });
});

describe("cutting in the page", () => {
  const restore = [];
  const define = (name, get) => {
    const was = Object.getOwnPropertyDescriptor(Element.prototype, name);
    Object.defineProperty(Element.prototype, name, {
      configurable: true,
      get,
    });
    restore.push(() => Object.defineProperty(Element.prototype, name, was));
  };
  afterEach(() => {
    vi.restoreAllMocks();
    restore.splice(0).forEach((back) => back());
    document.body.innerHTML = "";
  });

  const message = (lines, attributes = "") => {
    const ask = document.createElement("div");
    ask.className = "ask";
    if (attributes) ask.setAttribute(attributes, "");
    ask.innerHTML = `<div class="win" data-lines="${lines}">words</div><span class="hides"></span>`;
    document.body.appendChild(ask);
    return ask;
  };

  it("leaves whole what would lose less than three lines, and what one opened", () => {
    define("scrollHeight", function high() {
      return Number(this.dataset?.lines ?? 0) * LINE;
    });
    const near = message(6);
    const long = message(12);
    const opened = message(12, "data-whole");
    const heights = new WeakMap();
    const slack = 3 * LINE - 4;
    const cut = () =>
      cutMessages(
        [near, long, opened].map((ask) => ({ ask, rows: 4, slack })),
        { heights, stamp: "480" },
      );
    cut();
    expect(near).not.toHaveAttribute("data-cut");
    expect(near).not.toHaveAttribute("data-long");
    expect(long).toHaveAttribute("data-cut");
    expect(long).toHaveAttribute("data-off");
    expect(long.querySelector(".win").scrollTop).toBe(9 * LINE);
    expect(opened).toHaveAttribute("data-long");
    expect(opened).not.toHaveAttribute("data-cut");
    // As typed it is measured once for a width: cut, it is lower.
    long.querySelector(".win").dataset.lines = "3";
    cut();
    expect(long).toHaveAttribute("data-cut");
  });
});
