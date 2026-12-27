import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import { Themed } from "src/sections/projects/TracesDrawer/reader/__tests__/Talk";
import { found } from "src/sections/projects/TracesDrawer/reading/__tests__/conversations";
import { ListContext, TopicList } from "../ReaderList";

// The list of a topic's conversations, as the topic page hands it to the
// screen: opened from "2 of 3", beside the words of the one that is open.

const row = (id, title, extra = {}) => ({
  unit_id: id,
  outcome: "unresolved",
  ask: "Hello",
  diagnosis: found({
    title,
    quotes: [{ text: "Your refund is done.", turn: 1, broke: true }],
    ...extra,
  }),
});
const ROWS = {
  a: row("a", "Unchanged code claimed fixed"),
  b: row("b", "Refund claimed too early"),
  c: row("c", "Wrong order cancelled"),
};
const IDS = Object.keys(ROWS);

let moved;
const show = vi.fn();
const listOf = ({ ids = IDS, id = "b", rows = ROWS, ...more } = {}) => ({
  walk: {
    ids,
    total: ids.length,
    index: ids.indexOf(id),
    stand: Math.max(0, ids.indexOf(id)),
    rowAt: (k) => rows[ids[k]] ?? null,
    show,
    checked: null,
    counts: { every: ids.length, outcomes: null },
    ...more.walk,
  },
  only: "",
  onOnly: vi.fn(),
  name: "Refund status",
  one: "session",
  opened: new Set(["a"]),
  ...more.given,
});
function mount(given = listOf(), props = {}) {
  const calls = { onPick: vi.fn(), onShow: vi.fn(), onClose: vi.fn() };
  const ui = (now) => (
    <Themed>
      <ListContext.Provider value={now}>
        <TopicList
          wide
          register={(move) => {
            moved = move;
          }}
          {...calls}
          {...props}
        />
      </ListContext.Provider>
    </Themed>
  );
  const page = render(ui(given));
  return { ...calls, given, again: (now) => page.rerender(ui(now)) };
}
const list = () =>
  screen.getByRole("group", { name: /^Conversations of this/ });
const lines = () => within(list()).getAllByRole("listitem");
const line = () => document.activeElement.dataset.line;
const press = (key, extra) =>
  fireEvent.keyDown(document.activeElement, { key, ...extra });

beforeEach(() => {
  vi.clearAllMocks();
});

describe("the list a conversation was opened from", () => {
  it("says of each what broke, how it ended, what was asked and the words", () => {
    mount();
    expect(lines()).toHaveLength(3);
    // Plain in every row but the one in sight, which has its sentence.
    expect(lines()[0]).toHaveTextContent(
      /^Unchanged code claimed fixedUnresolvedAsked: Hello.*Your refund is done\./,
    );
    expect(list().querySelectorAll(".q.red")).toHaveLength(1);
    expect(lines()[1].querySelector(".q.red")).toHaveTextContent(
      "Your refund is done.",
    );
    const here = within(lines()[1]).getByRole("button");
    expect(here).toHaveFocus();
    expect(here).toHaveAttribute("aria-current", "true");
    // Its rows are read with their words, a page at a time.
    expect(show).toHaveBeenCalledWith([0]);
  });

  it("shows each beside it with the arrows and with J and K, and stays", () => {
    const { onShow, onPick } = mount();
    press("ArrowDown");
    expect(onShow).toHaveBeenLastCalledWith("c");
    moved(-1);
    expect(onShow).toHaveBeenLastCalledWith("b");
    expect(onPick).not.toHaveBeenCalled();
    fireEvent.click(within(lines()[0]).getByRole("button"));
    expect(onPick).toHaveBeenCalledWith("a");
  });

  it("only moves the line in one column, where it covers the words", () => {
    const { onShow } = mount(listOf(), { wide: false });
    press("ArrowDown");
    expect(line()).toBe("2");
    expect(onShow).not.toHaveBeenCalled();
  });

  it("counts those that were opened, then those somebody checked", () => {
    const { again } = mount();
    expect(list()).toHaveTextContent("1 of 3 opened, none checked yet");
    again(listOf({ walk: { checked: { total: 2, right: 1 } } }));
    expect(list()).toHaveTextContent("2 of 3 checked, 1 right, 1 wrong");
  });

  it("says of a row what somebody found of its reading", () => {
    const verdict = { verdict: "wrong", nothing_broke: true, turn: null };
    const rows = { ...ROWS, c: row("c", "Wrong order", { verdict }) };
    mount(listOf({ rows }));
    expect(lines()[2]).toHaveTextContent("Nothing broke, Unresolved");
  });

  it("leads to the next one that was not opened", () => {
    const opened = new Set(["a", "b"]);
    const { onPick, again } = mount(listOf({ given: { opened } }));
    fireEvent.click(screen.getByRole("button", { name: "Next not opened" }));
    expect(onPick).toHaveBeenCalledWith("c");
    again(listOf({ given: { opened: new Set(IDS) } }));
    expect(
      screen.queryByRole("button", { name: "Next not opened" }),
    ).toBeNull();
  });

  it("gives back with Escape the part and the conversation it was opened at", () => {
    const { onClose, given, again } = mount();
    again({ ...given, only: "badly" });
    press("Escape");
    expect(given.onOnly).toHaveBeenCalledWith("");
    expect(onClose).toHaveBeenCalledWith({ back: true, undo: true });
  });
});

describe("the parts of the list", () => {
  const counts = {
    every: 58,
    badly: 21,
    outcomes: {
      unresolved: 19,
      partial: 0,
      unclear: 12,
      escalated: 2,
      resolved: 25,
    },
  };

  it("are how they ended, in the project's words, each with its number", () => {
    const labels = { unresolved: "Failed" };
    const { given } = mount(listOf({ walk: { counts }, given: { labels } }));
    const parts = screen.getByRole("group", {
      name: "Only those that ended this way",
    });
    expect(
      within(parts)
        .getAllByRole("button")
        .map((one) => one.textContent),
    ).toEqual([
      "All 58",
      "Ended badly 21",
      "Failed 19",
      "Unclear 12",
      "Escalated 2",
      "Resolved 25",
    ]);
    fireEvent.click(within(parts).getByText("Failed"));
    expect(given.onOnly).toHaveBeenCalledWith("unresolved");
  });

  it("are not there before they were counted, or where all ended alike", () => {
    const { again } = mount();
    const parts = () =>
      screen.queryByRole("group", { name: "Only those that ended this way" });
    expect(parts()).toBeNull();
    const alike = { ...counts, outcomes: { unresolved: 58 } };
    again(listOf({ walk: { counts: alike } }));
    expect(parts()).toBeNull();
  });

  it("do not say the same number twice under two names", () => {
    const outcomes = { ...counts.outcomes, escalated: 0 };
    mount(listOf({ walk: { counts: { ...counts, badly: 19, outcomes } } }));
    expect(screen.queryByText("Ended badly")).toBeNull();
  });

  it("show the next one beside the list where the open one is not in it", () => {
    const { given, onShow, again } = mount();
    again({
      ...listOf({ ids: ["c"], id: "b" }),
      only: "unresolved",
      onOnly: given.onOnly,
    });
    expect(onShow).toHaveBeenCalledWith("c");
  });
});

describe("a long list", () => {
  const many = Array.from({ length: 50 }, (_, k) => `c${k}`);
  many[25] = "b";

  it("reaches the buttons around the rows with Tab, and closes at either end", () => {
    const { onClose } = mount(listOf({ ids: many }));
    expect(line()).toBe("25");
    // On the row Tab is left to the browser, which goes to the next button.
    expect(press("Tab")).toBe(true);
    expect(press("Tab", { shiftKey: true })).toBe(true);
    const more = screen.getByRole("button", { name: "Show 10 more" });
    more.focus();
    fireEvent.keyDown(more, { key: "ArrowUp" });
    expect(line()).toBe("25");
    fireEvent.click(more, { detail: 0 });
    // The keyboard goes on at the first of the rows that came.
    expect(line()).toBe("40");
    expect(press("Tab")).toBe(false);
    expect(onClose).toHaveBeenCalledWith({ back: true });
  });

  it("stands with the row one came from a third of the way down", () => {
    const define = (name, get) =>
      vi.spyOn(HTMLElement.prototype, name, "get").mockImplementation(get);
    const top = define("offsetTop", function at() {
      return 60 * Number(this.dataset.line ?? 0);
    });
    const height = define("clientHeight", function high() {
      return this.classList.contains("list") ? 600 : 0;
    });
    try {
      const ids = many.slice(0, 19);
      ids[15] = "b";
      mount(listOf({ ids }));
      expect(document.querySelector(".list").scrollTop).toBe(900 - 200);
    } finally {
      top.mockRestore();
      height.mockRestore();
    }
  });
});
