import React, { useState } from "react";
import PropTypes from "prop-types";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import ConversationReader from "src/sections/topics/conversation/ConversationReader";
import { withMine } from "../verdictModel";
import { answer, found, long, refund, said } from "./conversations";

const theme = createTheme({ palette: palette("light"), typography });
const AT = "2026-12-26T14:02:00Z";
const asha = (word) => ({
  verdict: "wrong",
  nothing_broke: false,
  turn: null,
  by: { id: "a", name: "Asha Rao" },
  mine: false,
  at: AT,
  ...word,
});

// The reader with a drawer that keeps what is said, as the real one does.
function Drawer({ data, words, can, onSay, ...props }) {
  const [list, setList] = useState(words);
  const say = (word) => {
    onSay(word);
    setList((was) => withMine(was, word, AT));
  };
  return (
    <ConversationReader
      id={data.unit_id}
      status="ready"
      data={data}
      verdict={{
        list,
        newest: list[0] ?? null,
        mine: list.find((one) => one.mine) ?? null,
        can,
        say,
      }}
      opened={new Set()}
      actions={[]}
      more={[]}
      topicName="Refund status"
      onOpen={() => {}}
      onOpened={() => {}}
      onClose={() => {}}
      {...props}
    />
  );
}
Drawer.propTypes = {
  data: PropTypes.object.isRequired,
  words: PropTypes.array.isRequired,
  can: PropTypes.bool,
  onSay: PropTypes.func.isRequired,
};

function mount(data, { words = [], can = true, ...props } = {}) {
  const onSay = vi.fn();
  const view = render(
    <MemoryRouter>
      <ThemeProvider theme={theme}>
        <Drawer data={data} words={words} can={can} onSay={onSay} {...props} />
      </ThemeProvider>
    </MemoryRouter>,
  );
  return { ...view, onSay };
}

const RIGHT = { verdict: "right", nothing_broke: false, turn: null };
const WRONG = { verdict: "wrong", nothing_broke: false, turn: null };
const reader = () => screen.getByTestId("conversation-reader");
const region = () => screen.getByRole("region", { name: /^The session/ });
const question = () =>
  screen.getByRole("group", { name: "Is this reading right?" });
const press = (name) =>
  fireEvent.click(within(question()).getByRole("button", { name }));
const key = (name, extra = {}, target = document.body) =>
  fireEvent.keyDown(target, { key: name, ...extra });
const state = () => document.getElementById("reader-state");

beforeEach(() => localStorage.clear());

describe("Is this reading right?", () => {
  it("stands beside the line that says nobody checked it", () => {
    mount(refund());
    expect(state()).toHaveTextContent("AI reading, not reviewed.");
    const [right, wrong] = within(question()).getAllByRole("button");
    expect([right.textContent, wrong.textContent]).toEqual(["Right", "Wrong"]);
    expect(right).toHaveAttribute("aria-pressed", "false");
    expect(right).toHaveAttribute("aria-keyshortcuts", "R");
    expect(wrong).toHaveAttribute("aria-keyshortcuts", "W");
  });

  it("lists who else answered, and when, once somebody did", async () => {
    const { unmount } = mount(refund());
    fireEvent.mouseOver(state());
    // Longer than a tooltip waits.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 250));
    });
    // There is nothing to list yet, and nothing for the keyboard to stop at.
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(state()).not.toHaveAttribute("tabindex");
    unmount();
    mount(refund(), {
      words: [
        asha({ nothing_broke: true }),
        asha({ verdict: "right", mine: true }),
      ],
    });
    expect(state()).toHaveAttribute("tabindex", "0");
    fireEvent.mouseOver(state());
    const list = await screen.findByRole("tooltip");
    expect(list).toHaveTextContent(
      /Asha Rao: wrong, nothing broke, 26 Dec, \d\d:\d\d.*You: right, 26 Dec/,
    );
  });

  it("is answered with a press, and the same press takes it back", () => {
    const { onSay } = mount(refund());
    press("Right");
    expect(onSay).toHaveBeenLastCalledWith(RIGHT);
    expect(state()).toHaveTextContent("You: right.");
    expect(
      within(question()).getByRole("button", { name: "Right" }),
    ).toHaveAttribute("aria-pressed", "true");
    // Right changes the line and nothing else.
    expect(reader()).not.toHaveAttribute("data-wrong");
    press("Wrong");
    expect(onSay).toHaveBeenLastCalledWith(WRONG);
    expect(state()).toHaveTextContent("You: wrong.");
    press("Wrong");
    expect(onSay).toHaveBeenLastCalledWith(null);
    expect(state()).toHaveTextContent("AI reading, not reviewed.");
  });

  it("is answered with R and W, and says it to a screen reader", () => {
    const { onSay, container } = mount(refund());
    const live = container.querySelector("[aria-live]");
    key("r");
    expect(onSay).toHaveBeenLastCalledWith(RIGHT);
    expect(live).toHaveTextContent("You: right.");
    key("W");
    expect(live).toHaveTextContent("You: wrong.");
    key("w");
    expect(onSay).toHaveBeenLastCalledWith(null);
    expect(live).toHaveTextContent("Your answer is taken back.");
    expect(onSay).toHaveBeenCalledTimes(3);
  });

  it("leaves the keys to what they are for elsewhere", () => {
    const { onSay } = mount(refund());
    key("r", { metaKey: true });
    key("r", { ctrlKey: true });
    key("w", { altKey: true });
    // Held down, it would say it and take it back again and again.
    key("r", { repeat: true });
    const field = document.createElement("input");
    document.body.append(field);
    key("r", {}, field);
    field.remove();
    expect(onSay).not.toHaveBeenCalled();
  });

  it("waits while the list of conversations is open", () => {
    const id = refund().unit_id;
    const walk = {
      ids: [id, "other"],
      total: 2,
      checked: { total: 1, right: 1 },
      index: 0,
      rowAt: () => null,
      prevId: null,
      nextId: "other",
      show: () => {},
    };
    const { onSay } = mount(refund(), { walk });
    fireEvent.click(screen.getByRole("button", { name: /show the list/ }));
    expect(screen.getByText("1 of 2 checked, 1 right")).toBeVisible();
    key("r");
    expect(onSay).not.toHaveBeenCalled();
  });

  it("gives the focus back to the words, so Space reads on", () => {
    mount(refund());
    fireEvent.click(within(question()).getByRole("button", { name: "Right" }), {
      detail: 1,
    });
    expect(region()).toHaveFocus();
  });

  it("is not asked of somebody who may only read, who sees the answers", () => {
    const { onSay } = mount(refund(), {
      can: false,
      words: [asha({ nothing_broke: true })],
    });
    expect(
      screen.queryByRole("group", { name: "Is this reading right?" }),
    ).toBeNull();
    expect(state()).toHaveTextContent("Asha Rao: wrong, nothing broke.");
    expect(screen.queryByRole("button", { name: "Nothing broke" })).toBeNull();
    key("r");
    expect(onSay).not.toHaveBeenCalled();
  });

  it("is not asked where there is nothing to check", () => {
    const { unmount } = mount(
      refund({ diagnosis: found({ by_model: false }) }),
    );
    expect(state()).toBeNull();
    unmount();
    mount(refund({ turns: [], text_missing: true }));
    expect(state()).toHaveTextContent("AI reading, not reviewed.");
    expect(
      screen.queryByRole("group", { name: "Is this reading right?" }),
    ).toBeNull();
  });
});

describe("a reading somebody found wrong", () => {
  it("has no red any more, for everybody, and says why", () => {
    mount(refund(), { words: [asha({ nothing_broke: true })] });
    expect(reader()).toHaveAttribute("data-wrong");
    expect(reader()).toHaveAttribute("data-quiet");
    expect(screen.getByRole("heading", { level: 4 })).toHaveTextContent(
      "The reading says it broke here. Asha Rao: nothing broke.",
    );
    expect(region()).toHaveAccessibleName("The session, 2 turns");
    // Every name says the same.
    expect(
      screen.getByRole("button", {
        name: /^Turn 1, where the reading says it broke, with quote A/,
      }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", {
        name: /^Quote A, Agent, turn 1, where the reading says it broke:/,
      }),
    ).toBeVisible();
    expect(
      within(region()).getByRole("heading", {
        level: 3,
        name: /^Turn 1 of 2.*, where the reading says it broke$/,
      }),
    ).toBeInTheDocument();
  });

  it("says so where the sentence leads to a quote, as at its letter", () => {
    const diagnosis = found({
      sentence: "The agent said “refund is done” while it was pending",
    });
    const place = (words) => {
      const { unmount } = mount(refund({ diagnosis }), { words });
      const title = reader().querySelector("button.door").title;
      unmount();
      return title;
    };
    expect(place([])).toBe("Quote A, Agent, turn 1, where it broke");
    expect(place([asha()])).toBe(
      "Quote A, Agent, turn 1, where the reading says it broke",
    );
  });

  it("is red again once a newer word finds it right", () => {
    mount(refund(), { words: [asha()] });
    key("r");
    expect(reader()).not.toHaveAttribute("data-quiet");
    // Its sentence says why, so the heading does not.
    expect(screen.getByRole("heading", { level: 4 })).toHaveTextContent(
      /^Broke here$/,
    );
    expect(state()).toHaveTextContent("You: right.");
    // The other word is not lost.
    expect(state()).toHaveTextContent("1 more answered.");
  });

  it("asks nothing, and takes one press more for what is right", () => {
    const { onSay } = mount(refund());
    expect(screen.queryByRole("button", { name: "Nothing broke" })).toBeNull();
    expect(screen.queryByRole("button", { name: "It broke here" })).toBeNull();
    key("w");
    const nothing = screen.getByRole("button", { name: "Nothing broke" });
    expect(nothing).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(nothing);
    expect(onSay).toHaveBeenLastCalledWith({ ...WRONG, nothing_broke: true });
    expect(state()).toHaveTextContent("You: wrong, nothing broke.");
    expect(screen.getByRole("heading", { level: 4 })).toHaveTextContent(
      /^The reading says it broke here$/,
    );
    fireEvent.click(screen.getByRole("button", { name: "Nothing broke" }));
    expect(onSay).toHaveBeenLastCalledWith(WRONG);
    expect(state()).toHaveTextContent("You: wrong.");
  });

  it("is red where a person says it broke", () => {
    const { onSay } = mount(refund());
    key("w");
    // Under every opened reply: turn 2 is opened from the list of the turns.
    fireEvent.click(screen.getByRole("button", { name: /^Turn 2:/ }));
    const second = region().querySelector('[data-x="2"]');
    fireEvent.click(
      within(second).getByRole("button", { name: "It broke here" }),
    );
    expect(onSay).toHaveBeenLastCalledWith({ ...WRONG, turn: 2 });
    expect(state()).toHaveTextContent("You: wrong, broke in turn 2.");
    expect(
      within(second).getByRole("heading", {
        level: 4,
        name: "Broke here, by you",
      }),
    ).toBeVisible();
    expect(region()).toHaveAccessibleName(
      "The session, 2 turns, broke in turn 2",
    );
    // In the list of the turns too, as a way there.
    const list = screen.getByRole("navigation", { name: /^Turns/ });
    const lines = within(list).getAllByRole("button");
    expect(lines.at(-1)).toHaveTextContent("Broke here, by you");
    expect(lines.at(-1)).toHaveClass("said");
  });

  it("stays red where the person means the same reply for another reason", () => {
    mount(refund(), { words: [asha({ turn: 1 })] });
    expect(reader()).toHaveAttribute("data-wrong");
    expect(reader()).not.toHaveAttribute("data-quiet");
    expect(screen.getByRole("heading", { level: 4 })).toHaveTextContent(
      /^Broke here, by Asha Rao$/,
    );
    expect(state()).toHaveTextContent("Asha Rao: wrong, another reason.");
  });

  it("is red where a person says so, though no quote bears the reading out", () => {
    const quotes = [{ text: "All of these need a paid account.", turn: 1 }];
    const data = refund({ diagnosis: found({ quotes }) });
    const place = (turn) => {
      const { unmount } = mount(data, { words: turn ? [asha({ turn })] : [] });
      const heads = within(region()).getAllByRole("heading", { level: 4 });
      const red = heads.map(
        (one) => !one.closest(".here").classList.contains("off"),
      );
      unmount();
      return red;
    };
    expect(place(null)).toEqual([false]);
    expect(place(1)).toEqual([true]);
    expect(place(2)).toEqual([false, true]);
  });

  it("leads from the reading's place to the person's", () => {
    mount(refund(), { words: [asha({ turn: 2 })] });
    const why = within(region()).getAllByRole("heading", { level: 4 })[0];
    expect(why).toHaveTextContent(
      "The reading says it broke here. Asha Rao: broke in turn 2.",
    );
    fireEvent.click(within(why).getByRole("button", { name: "turn 2" }));
    expect(region().querySelector('[data-x="2"]')).toHaveFocus();
  });

  it("says the same on the numbers of the turns, in one column", () => {
    mount(refund(), { words: [asha({ turn: 2 })], size: 480 });
    const numbers = screen.getByRole("navigation", { name: /^Turns/ });
    expect(
      within(numbers)
        .getAllByRole("button", { name: /^Turn / })
        .map((one) => [one.getAttribute("aria-label"), one.className]),
    ).toEqual([
      [
        "Turn 1, where the reading says it broke, with quote A",
        expect.not.stringContaining("red"),
      ],
      ["Turn 2, broke here, by Asha Rao", expect.stringContaining("red")],
    ]);
  });

  it("keeps the person's turn in the list of a long conversation", () => {
    mount(long(120, 3), { words: [asha({ turn: 90 })] });
    const list = screen.getByRole("navigation", { name: /^Turns/ });
    expect(
      within(list).getByRole("button", {
        name: /^Turn 90, broke here, by Asha Rao/,
      }),
    ).toBeVisible();
    expect(within(list).getByText("Broke here, by Asha Rao")).toBeVisible();
  });

  it("offers no turn of a recorded call, only that nothing broke", () => {
    mount(
      answer(
        [
          said(1, "user", "Hello"),
          said(1, "agent", "Hi, who is calling?"),
          said(1, "user", "Ana"),
          said(1, "agent", "Your refund is done.", { broke: true }),
        ],
        { unit_label: { one: "session", many: "sessions" } },
      ),
    );
    key("w");
    expect(screen.getByRole("button", { name: "Nothing broke" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "It broke here" })).toBeNull();
  });
});

describe("while the words are on their way", () => {
  it.each([
    ["nothing broke", { nothing_broke: true }, "nothing broke", true],
    ["another place", { turn: 2 }, "broke in turn 2", true],
    ["the same place", { turn: 1 }, "another reason", false],
  ])("says what the list knows of the reading: %s", (_, word, said1, quiet) => {
    mount(refund(), {
      status: "loading",
      known: {
        unit_id: refund().unit_id,
        outcome: "unresolved",
        diagnosis: found({ verdict: asha(word) }),
      },
    });
    expect(state()).toHaveTextContent(`Asha Rao: wrong, ${said1}.`);
    expect(reader().hasAttribute("data-quiet")).toBe(quiet);
  });
});
