import React from "react";
import { act as act_, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import { readingOver } from "../../reading/readingModel";
import {
  answer,
  found,
  long,
  refund,
  said,
  talkOf,
} from "../../reading/__tests__/conversations";
import { readConversation } from "../conversationModel";
import { ReaderContext } from "../readerContext";
import TurnList, { TurnRail } from "../TurnList";
import { Themed } from "./Talk";

// The list of the turns: with nothing said of them, and with a reading.

const act = { go: vi.fn(), toWords: vi.fn(), toClaim: vi.fn() };
const calls = { onGo: vi.fn(), onLoad: vi.fn(), onFigure: vi.fn() };

function mount(data, { read = true, verdicts = [], change, ...props } = {}) {
  const { exchanges: all, reading } = talkOf(data);
  const exchanges = change ? change(all) : all;
  const over = read ? readingOver(exchanges, { ...reading, verdicts }) : null;
  const { wide = true, total = null } = props;
  const List = wide ? TurnList : TurnRail;
  return render(
    <Themed>
      <ReaderContext.Provider
        value={{ model: readConversation(exchanges, { total }), wide, act }}
      >
        <List
          exchanges={exchanges}
          loaded={[[exchanges[0].index, exchanges.at(-1).index]]}
          total={null}
          reading={0}
          figure={null}
          found={null}
          over={over}
          {...calls}
          {...props}
        />
      </ReaderContext.Provider>
    </Themed>,
  );
}
const lines = () => [...document.querySelectorAll(".turns ol .tl")];
const line = (n) => document.querySelector(`[data-go="${n}"]`);
const wrong = (extra) => ({
  verdict: "wrong",
  nothing_broke: false,
  turn: null,
  by: { id: "a", name: "Asha" },
  mine: false,
  at: "2026-12-26T14:02:00Z",
  ...extra,
});

beforeEach(() => {
  vi.clearAllMocks();
});

describe("the turns without a reading", () => {
  it("are one line each in the user's own words, with how long they took", () => {
    mount(refund(), { read: false });
    expect(lines()).toHaveLength(2);
    expect(line(1)).toHaveTextContent(
      /^1I was charged twice, please refund one\..*1\.2 s$/,
    );
    expect(line(1)).toHaveAttribute("aria-current", "true");
    expect(document.querySelector(".turns")).not.toHaveTextContent(
      /broke|AI|came after/,
    );
    fireEvent.click(line(2));
    expect(calls.onGo).toHaveBeenCalledWith(1, expect.anything());
  });

  it("say what failed in them", () => {
    mount(refund(), {
      read: false,
      change: ([one, two]) => [
        {
          ...one,
          toolCount: 1,
          failedToolCount: 1,
          failedTools: ["refund.create"],
        },
        two,
      ],
    });
    expect(line(1)).toHaveAccessibleName(/1 tool call, refund\.create failed/);
  });

  it("give no number of tool calls where only some of them are known", () => {
    const some = (failedTools) => {
      const { unmount } = mount(refund(), {
        read: false,
        change: ([one, two]) => [
          { ...one, toolCount: null, failedToolCount: null, failedTools },
          two,
        ],
      });
      const name = line(1).getAttribute("aria-label");
      unmount();
      return name;
    };
    expect(some(["refund.create"])).toMatch(
      /^Turn 1, Tool calls, refund\.create failed: /,
    );
    expect(some(["refund.create", "refund.status"])).toMatch(
      /^Turn 1, Tool calls, some failed: /,
    );
    expect(some([])).toMatch(/^Turn 1: /);
  });

  it("offer another figure only where more than one was recorded", () => {
    const { unmount } = mount(refund(), { read: false });
    expect(screen.queryByRole("button", { name: /^Duration/ })).toBeNull();
    unmount();
    mount(refund(), {
      read: false,
      change: (all) => all.map((one, k) => ({ ...one, cost: 0.01 * (k + 1) })),
    });
    fireEvent.click(screen.getByRole("button", { name: /Duration/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Cost" }));
    expect(calls.onFigure).toHaveBeenCalledWith("cost");
  });

  it("give way for how often something was found in them", () => {
    mount(refund(), { read: false, found: new Map([[1, 3]]) });
    expect(line(2)).toHaveTextContent(/3$/);
    expect(line(1)).toHaveClass("miss");
  });

  it("say which of them are not loaded, with a way to them", () => {
    mount(long(4, 1), {
      read: false,
      total: 40,
      change: (all) => [all[0], { ...all[1], index: 19 }],
      loaded: [
        [0, 0],
        [19, 19],
      ],
    });
    expect(
      screen.getByRole("button", {
        name: "Turns 2 to 19 are not loaded yet",
      }),
    ).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", {
        name: "Turns 21 to 40 are not loaded yet",
      }),
    );
    expect(calls.onLoad).toHaveBeenCalledWith(20);
  });
});

describe("the turns with a reading", () => {
  const late = () =>
    answer(
      [
        said(1, "user", "Hello"),
        said(1, "agent", "Hello."),
        said(2, "user", "Refund the second charge of 49.90 please"),
        said(
          2,
          "agent",
          "Your refund is done. It will be on your card within one or two weeks.",
        ),
      ],
      {
        diagnosis: found({
          broke_turn: 2,
          quotes: [
            {
              text: "Your refund is done. It will be on your card within one or two weeks.",
              turn: 2,
            },
            { text: "the second charge", turn: 2 },
          ],
        }),
      },
    );

  it("say which one broke, and hold the quotes under the turn they are of", () => {
    mount(late());
    expect(line(2)).toHaveTextContent(/broke/);
    expect(line(2)).toHaveAccessibleName(
      /^Turn 2, broke, with quotes A and B: Refund the second/,
    );
    const quote = document.querySelector(".tl.qt[data-v='B']");
    expect(quote).toHaveClass("two");
    fireEvent.click(quote, { detail: 1 });
    expect(act.toWords).toHaveBeenCalledWith("B", { mouse: true });
    expect(document.querySelector(".turns")).toHaveTextContent(
      "Nothing came after.",
    );
  });

  it("do not move once somebody found the reading wrong", () => {
    const shape = () =>
      [...document.querySelectorAll(".turns ol .tl")].map((one) => [
        one.className,
        one.querySelector(".t").textContent,
      ]);
    const { unmount } = mount(late());
    const before = shape();
    unmount();
    mount(late(), { verdicts: [wrong()] });
    expect(shape()).toEqual(before);
    expect(line(2)).toHaveTextContent(/AI: broke/);
    expect(document.querySelector(".turns .red")).toBeNull();
  });

  it("name the place somebody gave beside the reading's", () => {
    mount(late(), { verdicts: [wrong({ turn: 1 })] });
    expect(line(1)).toHaveTextContent(/broke, by Asha/);
    expect(line(2)).toHaveTextContent(/AI: broke/);
  });

  it("are the place to choose from where it broke instead", () => {
    const onChoose = vi.fn();
    mount(late(), { onChoose });
    expect(line(1)).toHaveAccessibleName(/^It broke in turn 1/);
    fireEvent.click(line(1));
    expect(onChoose).toHaveBeenCalledWith(0);
    expect(calls.onGo).not.toHaveBeenCalled();
    // The arrows still only go there, and stay in the list.
    line(1).focus();
    fireEvent.keyDown(line(1), { key: "ArrowDown" });
    expect(calls.onGo).toHaveBeenLastCalledWith(1, { stay: true });
    expect(onChoose).toHaveBeenCalledTimes(1);
  });

  it("go with the arrows from line to line, onto the quotes too", () => {
    mount(late());
    line(1).focus();
    fireEvent.keyDown(line(1), { key: "ArrowDown" });
    expect(document.activeElement).toHaveAttribute("data-go", "2");
    expect(calls.onGo).toHaveBeenLastCalledWith(1, { stay: true });
    fireEvent.keyDown(document.activeElement, { key: "ArrowDown" });
    expect(act.toWords).toHaveBeenLastCalledWith("B", { stay: true });
  });
});

describe("one column", () => {
  it("shows the turns as numbers, the broken one with its word and letters", () => {
    mount(refund(), { wide: false });
    const rail = document.querySelector(".rail");
    expect(rail).toHaveTextContent(/1 ?broke/);
    fireEvent.click(rail.querySelector("[data-go='2']"));
    expect(calls.onGo).toHaveBeenCalledWith(1, expect.anything());
  });

  it("keeps the tooltip of a number off the turn it leads to", () => {
    vi.useFakeTimers();
    try {
      mount(refund(), { wide: false });
      const tip = () => screen.queryByRole("tooltip");
      const rest = (ms) => act_(() => vi.advanceTimersByTime(ms));
      fireEvent.mouseOver(line(2));
      rest(700);
      expect(tip()).toHaveAttribute("data-popper-placement", "top");
      fireEvent.click(line(2), { detail: 1 });
      rest(700);
      expect(tip()).toBeNull();
      // It is back for whoever comes back.
      fireEvent.mouseLeave(line(2));
      fireEvent.mouseOver(line(2));
      rest(700);
      expect(tip()).toBeVisible();
    } finally {
      vi.useRealTimers();
    }
  });

  it("chooses where it broke only with a press on a number", () => {
    const onChoose = vi.fn();
    mount(long(70, 50), { wide: false, onChoose });
    // The turns the row has no room for are gone to.
    const [between] = screen.getAllByRole("button", { name: /^Turns \d+ to/ });
    const first = Number(between.getAttribute("aria-label").split(" ")[1]);
    fireEvent.click(between);
    expect(calls.onGo).toHaveBeenLastCalledWith(first - 1, expect.anything());
    // So are the neighbours, with the arrows.
    line(1).focus();
    fireEvent.keyDown(line(1), { key: "ArrowRight" });
    expect(calls.onGo).toHaveBeenLastCalledWith(1, { stay: true });
    expect(onChoose).not.toHaveBeenCalled();
    fireEvent.click(line(2));
    expect(onChoose).toHaveBeenCalledWith(1);
  });
});
