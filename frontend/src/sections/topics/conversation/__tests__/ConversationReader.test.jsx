import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import {
  answer,
  called,
  found,
  long,
  refund,
  said,
} from "src/sections/projects/TracesDrawer/reading/__tests__/conversations";
import ConversationReader from "../ConversationReader";

const theme = createTheme({ palette: palette("light"), typography });
const ID = refund().unit_id;

const walkOf = (ids, id, rows = {}) => ({
  ids,
  total: ids.length,
  index: ids.indexOf(id),
  away: ids.includes(id) ? "" : "range",
  rowAt: (k) => rows[ids[k]] ?? null,
  prevId: ids[ids.indexOf(id) - 1] ?? null,
  nextId: ids[ids.indexOf(id) + 1] ?? null,
  show: vi.fn(),
});

function mount(data, props = {}) {
  const calls = {
    onOpen: vi.fn(),
    onOpened: vi.fn(),
    onClose: vi.fn(),
    copyLink: vi.fn(),
    onRetry: vi.fn(),
  };
  const ui = (d, extra = {}) => (
    <MemoryRouter>
      <ThemeProvider theme={theme}>
        <ConversationReader
          id={ID}
          status="ready"
          data={d}
          opened={new Set()}
          actions={[]}
          more={[]}
          topicName="Refund status"
          {...calls}
          {...props}
          {...extra}
        />
      </ThemeProvider>
    </MemoryRouter>
  );
  const view = render(ui(data));
  return {
    ...calls,
    ...view,
    again: (d, extra) => view.rerender(ui(d, extra)),
  };
}

const words = () => screen.getByRole("region", { name: /^The / });
// What a button says, without the sign a copy of the words around it takes.
const SKIPPED = "[…]\n";
const says = (button) => button.textContent.replace(SKIPPED, "");
const key = (name, target = document.body) =>
  fireEvent.keyDown(target, { key: name });

beforeEach(() => {
  localStorage.clear();
});

describe("a conversation that broke", () => {
  it("says what broke and opens on the reply where it did", () => {
    mount(refund());
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Refund claimed too early",
      }),
    ).toBeVisible();
    expect(screen.getByText("AI reading, not reviewed.")).toBeVisible();
    expect(
      screen.getByText(/User asked again and corrected the agent\./),
    ).toBeVisible();
    expect(
      screen.getByRole("heading", { level: 4, name: /^Broke here/ }),
    ).toHaveTextContent(/^Broke here$/);
    // The words of the reply that broke are marked red, with their letter.
    const mark = words().querySelector("mark.q.red");
    expect(mark).toHaveAttribute("data-v", "A");
    expect(
      within(words()).getByRole("button", {
        name: "Quote A: back to the reading",
      }),
    ).toBeVisible();
    expect(words()).toHaveAccessibleName(
      "The session, 2 turns, broke in turn 1",
    );
  });

  it("says before the sentence that none of its quotes is there", () => {
    const quotes = [
      { text: "All of these need a paid account.", turn: 1 },
      { text: "You have to pay again", turn: 2 },
    ];
    const { container, unmount } = mount(
      refund({ diagnosis: found({ quotes }) }),
    );
    const none = screen.getByText(
      "Neither of its two quotes is in this session.",
    );
    const why = container.querySelector(".claim .why");
    expect(
      none.compareDocumentPosition(why) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(container.querySelector("[data-unfounded]")).not.toBeNull();
    expect(container.querySelector(".here.off")).not.toBeNull();
    unmount();
    // One that is there is enough to let the claim stand.
    mount(
      refund({
        diagnosis: found({ quotes: [quotes[0], found().quotes[0]] }),
      }),
    );
    expect(document.querySelector("[data-unfounded]")).toBeNull();
  });

  it("lists every turn in the user's own words, the quote under its turn", () => {
    mount(refund());
    const list = screen.getByRole("navigation", { name: /^Turns/ });
    expect(
      within(list).getByRole("heading", { name: "2 turns in 19 min" }),
    ).toBeVisible();
    const lines = within(list).getAllByRole("button");
    expect(lines.map((line) => line.getAttribute("aria-label"))).toEqual([
      "Turn 1, broke here, with quote A: I was charged twice, please refund one.",
      "Quote A, Agent, turn 1, where it broke: Your refund is done.",
      "Turn 2: It is not on my card. Is it really done?",
    ]);
    // One Tab stop for the whole list, on the turn that broke.
    expect(lines.map((line) => line.tabIndex)).toEqual([0, -1, -1]);
    expect(lines[0]).toHaveAttribute("aria-current", "true");
  });

  it("gives a conversation of one turn the same column", () => {
    const one = (messages, extra) => {
      const view = mount(
        answer(messages, {
          diagnosis: found({ metrics: { ...found().metrics, turns: 1 } }),
          ...extra,
        }),
      );
      return view;
    };
    const { unmount } = one([
      said(1, "user", "Refund one please."),
      said(1, "agent", "Your refund is done.", { broke: true }),
    ]);
    const list = screen.getByRole("navigation", { name: /^Turns/ });
    expect(
      within(list)
        .getAllByRole("button")
        .map((line) => line.textContent),
    ).toEqual(["1Refund one please.", "AYour refund is done."]);
    // The letters stand there, not behind the sentence as well.
    expect(document.querySelector(".claim .why .fn")).toBeNull();
    unmount();
    // Only a question and its answer: they stand side by side already.
    one([said(1, "user", "Hi"), said(1, "agent", "Hello.")], {
      diagnosis: found({ failure_present: false, quotes: [] }),
    });
    expect(screen.queryByRole("navigation", { name: /^Turns/ })).toBeNull();
  });

  it("leads from the claim to the words and back", () => {
    mount(refund());
    const line = screen.getByRole("button", { name: /^Quote A, Agent/ });
    fireEvent.click(line);
    const letter = within(words()).getByRole("button", {
      name: "Quote A: back to the reading",
    });
    expect(letter).toHaveFocus();
    expect(line).toHaveAttribute("data-lit");
    expect(words().querySelector("mark")).toHaveAttribute("data-lit");
    fireEvent.click(letter);
    expect(line).toHaveFocus();
    // Pressed with the mouse, the words keep the focus and both ends the
    // light.
    fireEvent.click(line, { detail: 1 });
    expect(words().querySelector('[data-x="1"]')).toHaveFocus();
    expect(line).toHaveAttribute("data-lit");
    // A click on the marked words leads back too.
    fireEvent.click(words().querySelector("mark"), { detail: 1 });
    expect(line).toHaveAttribute("data-lit");
  });

  it("leads from a name or a number of the sentence to where it stands", () => {
    const talk = [
      said(1, "user", "Four tickets at 1/10 each, what are my odds?"),
      said(
        1,
        "agent",
        `Each draw is independent. ${"One has to look at the losses first. ".repeat(6)}So the odds of one win are 34.39% in all.`,
      ),
      said(2, "user", "Why not four tenths?"),
      said(2, "agent", "You are right. It is 4/10 or 40%, sorry.", {
        broke: true,
      }),
    ];
    mount(
      answer(talk, {
        diagnosis: found({
          sentence:
            "Agent reversed its correct 34.39% answer to 40% when pressed, the limit is 55%.",
          quotes: [{ text: "4/10 or 40%", turn: 2 }],
          broke_turn: 2,
        }),
      }),
    );
    const why = document.querySelector(".claim .why");
    expect(why).toHaveTextContent(
      "Agent reversed its correct 34.39% answer to 40% when pressed, the limit is 55%.",
    );
    const [right, wrong, ...others] = within(why).getAllByRole("button");
    // What does not stand in the conversation is no way anywhere.
    expect(others).toEqual([]);
    // The folded reply before the break shows the line that holds it.
    const line = words().querySelector('[data-x="1"] .folded .line');
    expect(line).toHaveTextContent(/^… .*the odds of one win are 34\.39%/);
    expect(line.querySelector(".q.door")).toHaveTextContent("34.39%");
    fireEvent.mouseOver(right);
    expect(line.querySelector(".q.door")).toHaveAttribute("data-lit");
    // Pressed, the reply it is in opens.
    fireEvent.click(right, { detail: 1 });
    const reply = words().querySelector('[data-x="1"] .reply.open');
    expect(reply.querySelector(".q.door")).toHaveTextContent("34.39%");
    expect(words().querySelector('[data-x="1"]')).toHaveFocus();
    // One inside a quote lights the quote and its letter.
    fireEvent.mouseOver(wrong);
    expect(words().querySelector('mark[data-v="A"]')).toHaveAttribute(
      "data-lit",
    );
  });

  it("reads the tool call and the reply after it as a pair", () => {
    mount(refund());
    const tools = within(words()).getByRole("group", { name: "1 tool call" });
    const row = within(tools).getByRole("button");
    expect(row).toHaveTextContent("refund.create");
    expect(row).toHaveTextContent("status pending");
    expect(tools.querySelector(".proof")).not.toBeNull();
    expect(row).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(within(tools).getByText("Input")).toBeVisible();
    expect(within(tools).getByText(/"order": 7/)).toBeVisible();
  });

  it("says once that a tool failed again and again for one reason", () => {
    const look = (k, error) =>
      called(1, "orders.lookup", `{"id": ${k}}`, "ok", error && { error });
    const calls = Array.from({ length: 20 }, (_, k) =>
      look(k, k % 4 === 1 ? "HTTP 503" : k === 6 && "not found"),
    );
    mount(
      answer([
        said(1, "user", "Refund it"),
        ...calls,
        said(1, "agent", "Your refund is done.", { broke: true }),
      ]),
    );
    const tools = within(words()).getByRole("group", {
      name: "20 tool calls, 6 failed",
    });
    const rows = () =>
      within(tools)
        .getAllByRole("button")
        .map((one) => says(one).replace(/^Tool: /, ""));
    // Four rows at most, so that the question stays above them: what failed
    // first is folded with the others, and no failure is counted twice.
    expect(rows()).toEqual([
      "17 more calls, 1 failed",
      "orders.lookupid 17Failed 5 times: HTTP 503",
      "orders.lookupid 18ok",
      "orders.lookupid 19ok",
    ]);
    // With all of them in the page each speaks for itself.
    fireEvent.click(within(tools).getByRole("button", { name: /^17 more/ }));
    expect(rows()).toHaveLength(20);
    expect(rows()[17]).toBe("orders.lookupid 17Failed: HTTP 503");
  });

  it("gives a third person on a call their own words", () => {
    const quotes = [{ text: "Your refund is refused", turn: 1 }];
    mount(
      answer(
        [
          said(1, "user", "Where is my refund?"),
          said(1, "agent", "Let me ask."),
          said(1, "other", "This is Dana. Your refund is refused."),
          said(1, "agent", "Sorry about that."),
        ],
        { diagnosis: found({ quotes }) },
      ),
    );
    const other = words().querySelector(".own");
    expect(other).toHaveTextContent(
      /^Someone else: This is Dana\. Your refund is refused/,
    );
    expect(other.closest(".reply")).toBeNull();
    expect(
      screen.getByRole("button", { name: /^Quote A, Someone else, turn 1/ }),
    ).toBeVisible();
  });

  it("holds More of how the user took it in its own row", () => {
    mount(refund());
    fireEvent.click(
      screen.getByRole("button", { name: "More on how the user took it" }),
    );
    expect(screen.getByText(/Frustrated by the/)).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: "Less on how the user took it" }),
    );
    expect(screen.queryByText(/Frustrated by the/)).toBeNull();
  });
});

describe("what a message may do", () => {
  it("shows markup as its characters and loads nothing", () => {
    const evil =
      'Look: <img src="https://x.invalid/a.png"> ![pic](https://x.invalid/b.png) [go](javascript:alert(1)) [ok](https://a.invalid)\n\n<script>alert(1)</script>';
    const { container } = mount(
      answer([
        said(1, "user", "<b>Hi</b>"),
        said(1, "agent", `${evil}\n\nYour refund is done.`, { broke: true }),
      ]),
    );
    expect(container.querySelector("script, img")).toBeNull();
    // In the words and in the list of turns.
    expect(screen.getAllByText(/<b>Hi<\/b>/)).toHaveLength(2);
    expect(words()).toHaveTextContent("[image: pic]");
    const link = screen.getByRole("link", { name: "ok" });
    expect(link).toHaveAttribute("rel", "noopener noreferrer nofollow");
    expect(
      screen.queryByRole("link", { name: "go" })?.getAttribute("href"),
    ).toBeFalsy();
  });

  it("sets pasted code as code, which scrolls in itself", () => {
    const trace =
      'Traceback (most recent call last):\n  File "a.py", line 3\n    x = 1 +\n          ^\nSyntaxError: no';
    mount(
      answer([
        said(1, "user", `It fails:\n\n${trace}\n\nwhy?`),
        said(1, "agent", "Your refund is done.", { broke: true }),
      ]),
    );
    const code = within(words().querySelector(".bub")).getByRole("group", {
      name: "Code",
    });
    expect(code.textContent).toBe(`${trace}\n`);
    expect(code).toHaveAttribute("dir", "ltr");
    expect(words().querySelector(".bub").textContent).toBe(
      `It fails:\n\n${trace}\n\nwhy?`,
    );
  });

  it("can't pose as one of the reader's own parts", () => {
    const { container } = mount(
      answer([
        said(1, "user", "Hi"),
        said(
          1,
          "agent",
          '<reader-letter data-v="A"></reader-letter><h4 class="what">Broke here</h4>\n\nYour refund is done.',
          { broke: true },
        ),
      ]),
    );
    expect(container.querySelectorAll(".what")).toHaveLength(1);
    expect(container.querySelectorAll(".talk .fn")).toHaveLength(1);
  });

  it("sets each text in its own direction and keeps the frame", () => {
    mount(
      answer([
        said(1, "user", "أين طلبي؟"),
        said(1, "agent", "1. مرحبا\n2. شكرا\n\nYour refund is done.", {
          broke: true,
        }),
      ]),
    );
    expect(within(words()).getByText("أين طلبي؟")).toHaveAttribute(
      "dir",
      "auto",
    );
    expect(words().querySelector("ol")).toHaveAttribute("dir", "rtl");
    expect(words().querySelector(".what [dir]")).toHaveAttribute("dir", "ltr");
  });
});

describe("folding", () => {
  const steps = Array.from(
    { length: 59 },
    (_, k) => `${k + 1}. A step that takes a few words to write down, ${k + 1}`,
  ).join("\n");

  it("folds a long reply around its quotes and names what it folds", () => {
    mount(
      answer(
        [
          said(1, "user", "List a hundred"),
          said(1, "agent", `Here:\n\n${steps}`, { broke: true }),
        ],
        {
          diagnosis: found({
            quotes: [{ text: "write down, 30", turn: 1 }],
          }),
        },
      ),
    );
    const reply = words().querySelector(".reply");
    const buttons = within(reply)
      .getAllByRole("button", { expanded: false })
      .map(says);
    expect(buttons[0]).toMatch(/^Items 1 to \d+$/);
    // The last item always shows: "59." alone proves it fell short.
    expect(reply.querySelector("ol > li:last-child")).not.toHaveAttribute(
      "hidden",
    );
    const items = [...reply.querySelectorAll("li[value]")];
    expect(items).toHaveLength(59);
    expect(items.filter((item) => item.hidden).length).toBeGreaterThan(20);
    // Unfolded at once, with the numbers they had.
    fireEvent.click(within(reply).getAllByRole("button")[0]);
    expect(items[1]).not.toHaveAttribute("hidden");
    expect(items[1]).toHaveAttribute("value", "2");
    const whole = within(words()).getByRole("button", { name: /^Whole reply/ });
    fireEvent.click(whole);
    expect([...reply.querySelectorAll("li")].some((item) => item.hidden)).toBe(
      false,
    );
    fireEvent.click(
      within(words()).getByRole("button", { name: "Fold the reply" }),
    );
    expect([...reply.querySelectorAll("li")].some((item) => item.hidden)).toBe(
      true,
    );
  });

  it("folds what stands before the first quoted words, also in a short reply", () => {
    const errors = Array.from(
      { length: 5 },
      (_, k) =>
        `${k + 1}. Mistake number ${k + 1}: ${"what is wrong with it. ".repeat(6)}`,
    );
    const text = `These are the mistakes:\n\n${errors.join("\n")}\n\nThe code:\n\n\`\`\`\nvalue = first(line)\n\`\`\``;
    const talk = [
      said(1, "user", "Why does it fail?"),
      said(1, "agent", text, { broke: true }),
    ];
    const quote = (words1) => ({
      diagnosis: found({ quotes: [{ text: words1, turn: 1 }] }),
    });
    const { unmount } = mount(answer(talk, quote("value = first(line)")));
    const folded = () =>
      within(words().querySelector(".reply"))
        .queryAllByRole("button", { expanded: false })
        .map(says);
    // What stands right before them stays.
    expect(folded()).toEqual(["Items 1 to 4"]);
    expect(screen.getByText("These are the mistakes:")).toBeVisible();
    expect(screen.getByText("The code:")).toBeVisible();
    unmount();
    // Nothing folds where the quoted words come first.
    mount(answer(talk, quote("These are the mistakes")));
    expect(folded()).toEqual([]);
  });

  it("keeps folded words in the page for the browser's own search", () => {
    document.documentElement.onbeforematch = null;
    const { container } = mount(long(12, 3));
    const hidden = [...container.querySelectorAll('[hidden="until-found"]')];
    delete document.documentElement.onbeforematch;
    const held = hidden.find((el) => el.textContent.startsWith("Answer 7."));
    expect(held).toBeDefined();
    act(() => {
      held.dispatchEvent(new Event("beforematch", { bubbles: true }));
    });
    expect(words().querySelector('[data-x="7"] .reply.open')).not.toBeNull();
  });

  it("shows the first lines of long code, and those around a quoted one", () => {
    const code = Array.from({ length: 200 }, (_, k) => `value_${k + 1} = ${k}`);
    mount(
      answer(
        [
          said(1, "user", "Write it"),
          said(1, "agent", `\`\`\`python\n${code.join("\n")}\n\`\`\``, {
            broke: true,
          }),
        ],
        {
          diagnosis: found({ quotes: [{ text: "value_150 = 149", turn: 1 }] }),
        },
      ),
    );
    const block = words().querySelector(".md-code");
    expect(block).toHaveTextContent("Python");
    const folds = within(block).getAllByRole("button", { expanded: false });
    expect(folds.map(says)).toEqual(["Lines 4 to 143", "Lines 157 to 200"]);
    // Copied across, the lines that are missing leave a sign, which nobody
    // hears.
    const sign = folds[0].querySelector(".skips");
    expect(sign).toHaveTextContent("[…]");
    expect(folds[0]).toHaveAccessibleName("Lines 4 to 143");
    expect(block.querySelector('[data-n="150"]')).toHaveTextContent(
      "value_150 = 149",
    );
    expect(block.querySelector('[data-n="150"] mark.red')).not.toBeNull();
    // The quoted line is read whole, the others run on.
    expect(block.querySelectorAll(".ln.whole")).toHaveLength(1);
    expect(block.querySelector('[data-n="150"]')).toHaveClass("whole");
  });

  it("opens and folds every other reply", () => {
    mount(long(6, 2));
    const open = () => words().querySelectorAll(".reply.open").length;
    expect(open()).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Show replies" }));
    expect(open()).toBe(6);
    fireEvent.click(screen.getByRole("button", { name: "Fold replies" }));
    expect(open()).toBe(1);
    // A line of the turns goes there and opens its reply.
    fireEvent.click(screen.getByRole("button", { name: /^Turn 5:/ }));
    expect(words().querySelector('[data-x="5"] .reply.open')).not.toBeNull();
  });

  it("holds five hundred turns, a few of them drawn", () => {
    mount(long(500, 253));
    expect(words().querySelectorAll(".turn").length).toBeLessThan(40);
    expect(
      screen.getByRole("button", { name: /^\d+ earlier turns/ }),
    ).toBeVisible();
    const later = screen.getByRole("button", { name: /later turns/ });
    const before = words().querySelectorAll(".turn").length;
    fireEvent.click(later);
    expect(words().querySelectorAll(".turn")).toHaveLength(before + 20);
    fireEvent.click(screen.getByRole("button", { name: /^Turn 500:/ }), {
      detail: 1,
    });
    expect(words().querySelector('[data-x="500"]')).toHaveFocus();
  });
});

describe("going through a list", () => {
  const ids = ["a", ID, "b"];
  const row = (id, title) => ({
    unit_id: id,
    outcome: "unresolved",
    ask: "Hello",
    diagnosis: found({
      title,
      quotes: [{ text: "Your refund is done.", turn: 1, broke: true }],
    }),
  });
  const rows = {
    a: row("a", "Unchanged code claimed fixed"),
    [ID]: row(ID, "Refund claimed too early"),
    b: row("b", "Wrong order cancelled"),
  };

  it("goes on with J and Next, back with K, and says where one is", () => {
    const { onOpen } = mount(refund(), { walk: walkOf(ids, ID, rows) });
    expect(
      screen.getByRole("button", {
        name: "Conversation 2 of 3: show the list",
      }),
    ).toHaveTextContent("2 of 3");
    // In the bar and at the end of the words, both with what waits there.
    const next = screen.getAllByRole("button", {
      name: "Next: Wrong order cancelled",
    });
    expect(next).toHaveLength(2);
    expect(
      screen.getByRole("button", {
        name: "Prev: Unchanged code claimed fixed",
      }),
    ).toBeEnabled();
    key("j");
    expect(onOpen).toHaveBeenLastCalledWith("b");
    key("k");
    expect(onOpen).toHaveBeenLastCalledWith("a");
    fireEvent.click(next[0]);
    expect(onOpen).toHaveBeenLastCalledWith("b");
  });

  it("tells the next one by what was asked where both have one name", () => {
    const named = {
      ...row("b", "Refund claimed too early"),
      ask: "**Where** is it?",
    };
    mount(refund(), { walk: walkOf(ids, ID, { ...rows, b: named }) });
    expect(
      screen.getAllByRole("button", { name: "Next: Where is it?" }),
    ).toHaveLength(2);
  });

  it("leaves the keys alone while one types, with a modifier, or without a list", () => {
    const { onOpen, unmount } = mount(refund(), {
      walk: walkOf(ids, ID, rows),
    });
    const field = document.createElement("input");
    document.body.appendChild(field);
    key("j", field);
    field.remove();
    fireEvent.keyDown(document.body, { key: "j", metaKey: true });
    expect(onOpen).not.toHaveBeenCalled();
    unmount();
    const map = mount(refund());
    key("j");
    expect(map.onOpen).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /^Next/ })).toBeNull();
  });

  it("stops at both ends and starts at the first for one outside the range", () => {
    const { unmount } = mount(refund(), { walk: walkOf([ID], ID, rows) });
    expect(screen.getByRole("button", { name: "Prev" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
    unmount();
    const outside = {
      ...walkOf(["a", "b"], ID, rows),
      prevId: null,
      nextId: "a",
    };
    const { onOpen } = mount(refund(), { walk: outside });
    expect(screen.getByText("Not in this time range")).toBeVisible();
    fireEvent.click(screen.getAllByRole("button", { name: /^Next: Unch/ })[0]);
    expect(onOpen).toHaveBeenCalledWith("a");
  });

  it("goes on from the place of one that was moved out, and says that it was", () => {
    const left = {
      ...walkOf(["a", "b"], ID, rows),
      away: "left",
      stand: 1,
      prevId: "a",
      nextId: "b",
    };
    const { onOpen } = mount(refund(), { walk: left });
    expect(
      screen.getByRole("button", {
        name: "No longer in this topic: show the list",
      }),
    ).toHaveTextContent("No longer in this topic");
    key("j");
    expect(onOpen).toHaveBeenLastCalledWith("b");
    key("k");
    expect(onOpen).toHaveBeenLastCalledWith("a");
  });

  it("says the next one to a screen reader, not the first, which the dialog says", () => {
    const { again, container } = mount(refund(), {
      walk: walkOf(ids, ID, rows),
    });
    const live = container.querySelector("[aria-live]");
    expect(live).toBeEmptyDOMElement();
    const next = refund({ unit_id: "b" });
    again(next, { id: "b", walk: walkOf(ids, "b", rows) });
    expect(live).toHaveTextContent(
      "3 of 3: Refund claimed too early. The agent said the refund was done while it was still pending.",
    );
    expect(words()).toHaveFocus();
  });

  it("says nothing twice: a line the arrows go to names itself", () => {
    const { again, container } = mount(refund(), {
      walk: walkOf(ids, ID, rows),
    });
    const live = container.querySelector("[aria-live]");
    const line = screen.getByRole("button", { name: /^Turn 1, broke/ });
    line.focus();
    fireEvent.keyDown(line, { key: "ArrowDown" });
    fireEvent.keyDown(document.activeElement, { key: "ArrowDown" });
    expect(live).toBeEmptyDOMElement();
    // A letter in the words has no words in its name.
    fireEvent.click(screen.getByRole("button", { name: /^Quote A, Agent/ }));
    expect(live).toHaveTextContent("Turn 1, Agent: Your refund is done.");
    fireEvent.click(screen.getByRole("button", { name: /show the list$/ }));
    fireEvent.keyDown(document.activeElement, { key: "ArrowDown" });
    again(refund({ unit_id: "b" }), { id: "b", walk: walkOf(ids, "b", rows) });
    expect(live).toHaveTextContent("Turn 1, Agent: Your refund is done.");
  });

  it("finds a conversation again as it was left", () => {
    const { again } = mount(refund(), { walk: walkOf(ids, ID, rows) });
    fireEvent.click(
      within(words()).getByRole("button", { name: /refund.create/ }),
    );
    again(refund({ unit_id: "b" }), { id: "b", walk: walkOf(ids, "b", rows) });
    expect(
      within(words()).getByRole("button", { name: /refund.create/ }),
    ).toHaveAttribute("aria-expanded", "false");
    again(refund(), { id: ID, walk: walkOf(ids, ID, rows) });
    expect(
      within(words()).getByRole("button", { name: /refund.create/ }),
    ).toHaveAttribute("aria-expanded", "true");
  });

  it("compares through the list, and Escape goes back to where it was opened", () => {
    const { onOpen, again } = mount(refund(), {
      walk: walkOf(ids, ID, rows),
      opened: new Set(["a"]),
    });
    fireEvent.click(screen.getByRole("button", { name: /show the list$/ }));
    const list = screen.getByRole("group", { name: /^Conversations of this/ });
    expect(within(list).getByText("1 of 3 opened")).toBeVisible();
    const lines = within(list).getAllByRole("listitem");
    expect(lines).toHaveLength(3);
    expect(within(lines[1]).getByRole("button")).toHaveFocus();
    expect(within(lines[1]).getByRole("button")).toHaveAttribute(
      "aria-current",
      "true",
    );
    // What broke, how it ended, what the user asked and the words that broke:
    // plain in every row but the one in sight, which has its sentence.
    expect(lines[0]).toHaveTextContent(
      /^Unchanged code claimed fixedUnresolvedAsked: Hello.*Your refund is done\./,
    );
    expect(list.querySelectorAll(".q.red")).toHaveLength(1);
    expect(lines[1].querySelector(".q.red")).toHaveTextContent(
      "Your refund is done.",
    );
    fireEvent.keyDown(document.activeElement, { key: "ArrowDown" });
    expect(onOpen).toHaveBeenLastCalledWith("b");
    again(refund({ unit_id: "b" }), { id: "b", walk: walkOf(ids, "b", rows) });
    key("Escape", document.activeElement);
    expect(onOpen).toHaveBeenLastCalledWith(ID);
    expect(
      screen.queryByRole("group", { name: /^Conversations of this/ }),
    ).toBeNull();
  });

  it("goes through those that ended badly, and says so where it counts", () => {
    const onBadly = vi.fn();
    const counts = { every: 3, badly: 1 };
    const all = { ...walkOf(ids, ID, rows), badly: false, counts, onBadly };
    const { onOpen, again } = mount(refund(), { walk: all });
    fireEvent.click(screen.getByRole("button", { name: /show the list$/ }));
    const both = screen.getByRole("group", { name: "Which conversations" });
    expect(within(both).getByRole("button", { name: "All 3" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.click(
      within(both).getByRole("button", { name: "Ended badly 1" }),
    );
    expect(onBadly).toHaveBeenLastCalledWith(true);
    // This one did not: the next that did stands beside the list.
    const walk = { ...walkOf(["b"], ID, rows), badly: true, counts, onBadly };
    again(refund(), { walk: { ...walk, stand: 0, nextId: "b" } });
    expect(onOpen).toHaveBeenLastCalledWith("b");
    again(refund({ unit_id: "b" }), {
      id: "b",
      walk: { ...walkOf(["b"], "b", rows), badly: true, counts, onBadly },
    });
    expect(
      screen.getByRole("button", {
        name: "Conversation 1 of 1 that ended badly: show the list",
      }),
    ).toHaveTextContent("1 of 1 that ended badly");
    // Escape takes all of it back.
    key("Escape", document.activeElement);
    expect(onBadly).toHaveBeenLastCalledWith(false);
    expect(onOpen).toHaveBeenLastCalledWith(ID);
  });

  it("reaches the buttons around the rows with Tab, and closes at either end", () => {
    const many = Array.from({ length: 50 }, (_, k) => `c${k}`);
    many[25] = ID;
    mount(refund(), { walk: walkOf(many, ID) });
    fireEvent.click(screen.getByRole("button", { name: /show the list$/ }));
    const list = () => screen.queryByRole("group", { name: /^Conversations/ });
    const tab = (shiftKey) =>
      fireEvent.keyDown(document.activeElement, { key: "Tab", shiftKey });
    const line = () => document.activeElement.dataset.line;
    expect(line()).toBe("25");
    // On the row Tab is left to the browser, which goes to the next button.
    expect(tab(false)).toBe(true);
    expect(tab(true)).toBe(true);
    const more = within(list()).getByRole("button", { name: "Show 10 more" });
    more.focus();
    fireEvent.keyDown(more, { key: "ArrowUp" });
    expect(line()).toBe("25");
    fireEvent.click(more, { detail: 0 });
    // The keyboard goes on at the first of the rows that came.
    expect(line()).toBe("40");
    expect(tab(false)).toBe(false);
    expect(list()).toBeNull();
  });

  it("opens the list with the row one came from a third of the way down", () => {
    const define = (name, get) =>
      vi.spyOn(HTMLElement.prototype, name, "get").mockImplementation(get);
    const top = define("offsetTop", function at() {
      return 60 * Number(this.dataset.line ?? 0);
    });
    const height = define("clientHeight", function high() {
      return this.classList.contains("list") ? 600 : 0;
    });
    try {
      const many = Array.from({ length: 19 }, (_, k) => `c${k}`);
      many[15] = ID;
      mount(refund(), { walk: walkOf(many, ID) });
      fireEvent.click(screen.getByRole("button", { name: /show the list$/ }));
      expect(document.querySelector(".list").scrollTop).toBe(900 - 200);
    } finally {
      top.mockRestore();
      height.mockRestore();
    }
  });

  it("counts as opened what was in sight for a second", () => {
    vi.useFakeTimers();
    try {
      const { onOpened } = mount(refund(), { walk: walkOf(ids, ID, rows) });
      act(() => vi.advanceTimersByTime(900));
      expect(onOpened).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(200));
      expect(onOpened).toHaveBeenCalledWith(ID);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("the keyboard", () => {
  it("puts the focus on the words, and Escape leaves the drawer to close", () => {
    mount(refund());
    expect(words()).toHaveFocus();
    const seen = vi.fn();
    document.addEventListener("keydown", seen);
    key("Escape", words());
    document.removeEventListener("keydown", seen);
    expect(seen).toHaveBeenCalled();
  });

  it("leaves Escape to the drawer while the mouse rests on a tooltip", async () => {
    mount(refund());
    const close = screen.getByRole("button", { name: "Close (Esc)" });
    fireEvent.mouseOver(close);
    expect(await screen.findByRole("tooltip")).toBeVisible();
    const seen = vi.fn();
    document.addEventListener("keydown", seen);
    key("Escape", words());
    document.removeEventListener("keydown", seen);
    expect(seen).toHaveBeenCalledTimes(1);
  });

  it("closes the tooltip of the line the keyboard is on, and stays there", async () => {
    mount(refund());
    // What a person sees of the focus, which this page has no way to know.
    const { matches } = Element.prototype;
    const spy = vi.spyOn(Element.prototype, "matches");
    spy.mockImplementation(function seenFocus(selector) {
      return selector === ":focus-visible"
        ? this === document.activeElement
        : matches.call(this, selector);
    });
    try {
      const next = screen.getByRole("button", { name: "Copy link" });
      fireEvent.keyDown(document.body, { key: "Tab" });
      act(() => next.focus());
      expect(await screen.findByRole("tooltip")).toBeVisible();
      key("Escape", next);
      await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
      expect(next).toHaveFocus();
    } finally {
      spy.mockRestore();
    }
  });

  it("gives the focus back to the words after a press of the mouse, not of a key", () => {
    mount(long(6, 2));
    const all = screen.getByRole("button", { name: "Show replies" });
    all.focus();
    fireEvent.click(all, { detail: 1 });
    expect(words()).toHaveFocus();
    const more = within(words()).getAllByRole("button", { name: "Raw" })[1];
    more.focus();
    fireEvent.click(more, { detail: 0 });
    expect(more).toHaveFocus();
    fireEvent.click(more, { detail: 1 });
    expect(more.closest(".turn")).toHaveFocus();
  });

  it("reads on with Space after a click on the claim, not on a button", () => {
    mount(refund());
    const region = words();
    region.scrollBy = vi.fn();
    Object.defineProperty(region, "clientHeight", { value: 800 });
    const claim = document.querySelector(".claim .why");
    fireEvent.keyDown(claim, { key: " " });
    expect(region.scrollBy).toHaveBeenLastCalledWith({ top: 720 });
    fireEvent.keyDown(claim, { key: " ", shiftKey: true });
    expect(region.scrollBy).toHaveBeenLastCalledWith({ top: -720 });
    fireEvent.keyDown(screen.getByRole("button", { name: "Copy link" }), {
      key: " ",
    });
    expect(region.scrollBy).toHaveBeenCalledTimes(2);
  });

  it("walks the turns with the arrows, onto the quotes too", () => {
    mount(refund());
    const line = screen.getByRole("button", { name: /^Turn 1, broke/ });
    line.focus();
    fireEvent.keyDown(line, { key: "ArrowDown" });
    expect(
      screen.getByRole("button", { name: /^Quote A, Agent/ }),
    ).toHaveFocus();
    fireEvent.keyDown(document.activeElement, { key: "ArrowDown" });
    expect(screen.getByRole("button", { name: /^Turn 2:/ })).toHaveFocus();
    fireEvent.keyDown(document.activeElement, { key: "Home" });
    expect(
      screen.getByRole("button", { name: /^Turn 1, broke/ }),
    ).toHaveFocus();
  });

  it("reads a reply as it was written, and copies a link to its turn", () => {
    const { copyLink } = mount(refund());
    const first = words().querySelector('[data-x="1"]');
    fireEvent.click(within(first).getByRole("button", { name: "Raw" }));
    expect(
      within(first).getByLabelText("The reply as written"),
    ).toHaveTextContent(/^Good news! Your refund is done\.A Anything else\?$/);
    fireEvent.click(
      within(first).getByRole("button", { name: "Copy link to turn 1" }),
    );
    expect(copyLink).toHaveBeenCalledWith(1);
    expect(document.querySelector("[aria-live]")).toHaveTextContent(
      "Link to turn 1 copied",
    );
    expect(
      within(first).getByRole("link", { name: "Open trace" }),
    ).toHaveAttribute("href", "/dashboard/observe/p1/trace/t-1");
  });
});

describe("one column", () => {
  it("shows the turns as numbers, the broken one with its word and letter", () => {
    mount(refund(), { size: 480 });
    const rail = screen.getByRole("navigation", { name: /^Turns/ });
    expect(
      within(rail).getByRole("button", {
        name: "Turn 1, broke here, with quote A",
      }),
    ).toHaveTextContent("1brokeA");
    // The letters stand at the sentence, where no list of turns shows them.
    expect(
      screen.getByRole("button", {
        name: "Quote A, Agent, turn 1, where it broke: Your refund is done.",
      }),
    ).toBeVisible();
    expect(screen.queryByRole("heading", { name: /turns in/ })).toBeNull();
  });

  it("keeps the actions first in the menu and at the end of the words", () => {
    const onClick = vi.fn();
    mount(refund(), {
      size: 480,
      actions: [{ id: "topic", text: "Open Refund status", onClick }],
    });
    fireEvent.click(screen.getByRole("button", { name: "Open Refund status" }));
    expect(onClick).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "More" }));
    const items = screen.getAllByRole("menuitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "Open Refund status",
      "Copy link",
      "Open in Observe",
      "Copy session ID",
    ]);
    fireEvent.click(items[0]);
    expect(onClick).toHaveBeenCalledTimes(2);
  });

  it("opens the claim in place from its bar, and Escape closes it first", () => {
    mount(refund(), { size: 480 });
    const bar = screen.getByRole("button", {
      name: "Refund claimed too early",
      hidden: true,
    });
    fireEvent.click(bar);
    expect(bar).toHaveAttribute("aria-expanded", "true");
    const told = document.querySelector(".told");
    // The whole sentence of how the user took it, with nothing to open.
    expect(told).toHaveTextContent("Frustrated by the wait.");
    const seen = vi.fn();
    document.addEventListener("keydown", seen);
    key("Escape", words());
    document.removeEventListener("keydown", seen);
    expect(document.querySelector(".told")).toBeNull();
    // The drawer never saw that key.
    expect(seen).not.toHaveBeenCalled();
  });
});

describe("states", () => {
  const known = {
    unit_id: ID,
    outcome: "unresolved",
    diagnosis: found(),
  };

  it("shows what the list knows while the words load", () => {
    mount(null, { status: "loading", known });
    expect(
      screen.getByRole("heading", { name: "Refund claimed too early" }),
    ).toBeVisible();
    expect(screen.getByText("2 turns")).toBeVisible();
    expect(
      screen.getByRole("status", { name: "Loading the conversation" }),
    ).toHaveAttribute("aria-busy", "true");
  });

  it("keeps the room of what comes, its actions not to be pressed yet", () => {
    const actions = [
      { id: "dataset", text: "Add to dataset", busy: true, onClick: vi.fn() },
    ];
    const { container, unmount } = mount(null, {
      status: "loading",
      known,
      actions,
    });
    expect(
      screen.getByRole("button", { name: "Add to dataset" }),
    ).toBeDisabled();
    expect(container.querySelector(".rail")).toBeNull();
    unmount();
    // One column: the row of the turns' numbers, the actions in the menu.
    const one = mount(null, { status: "loading", known, actions, size: 480 });
    expect(one.container.querySelector(".rail")).toHaveTextContent("Turn");
    expect(screen.queryByRole("button", { name: "Add to dataset" })).toBeNull();
  });

  it("offers Retry when it could not be read, with the claim still there", () => {
    const { onRetry } = mount(null, { status: "failed", known });
    expect(screen.getByText("Conversation unavailable")).toBeVisible();
    expect(
      screen.getByRole("heading", { name: "Refund claimed too early" }),
    ).toBeVisible();
    // A screen reader hears which one it is and that it is not there, and the
    // focus stands on the part with Retry.
    expect(document.querySelector("[aria-live]")).toHaveTextContent(
      "Refund claimed too early. Conversation unavailable.",
    );
    expect(
      screen.getByRole("region", { name: "Conversation unavailable" }),
    ).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalled();
  });

  it("shows nothing of one that is gone but the server's words", () => {
    mount(null, {
      status: "gone",
      known,
      message: "This session is no longer available",
    });
    expect(screen.getByText("No retained transcript")).toBeVisible();
    expect(
      screen.getByText("This session is no longer available"),
    ).toBeVisible();
    expect(screen.queryByText("Refund claimed too early")).toBeNull();
    ["Copy link", "More", "Retry"].forEach((name) =>
      expect(screen.queryByRole("button", { name })).toBeNull(),
    );
  });

  it.each([
    [{ text_missing: true }, "The words of this session are no longer stored."],
    [
      { text_missing: true, content_unavailable: true },
      "This session's text can't be shown.",
    ],
  ])("says which words are missing (%o)", (extra, sentence) => {
    const quotes = [
      { text: "Where is my refund?", turn: 1 },
      { text: "It is done", turn: 2 },
    ];
    mount(answer([], { ...extra, diagnosis: found({ quotes }) }));
    expect(screen.getByText(sentence)).toBeVisible();
    expect(
      screen.getByText(
        /Two quotes the reading kept are all there is to check it against\./,
      ),
    ).toBeVisible();
    expect(screen.getByText("Where is my refund?")).toBeVisible();
    expect(
      screen.getByText("By the reading it broke in turn 1 of 2."),
    ).toBeVisible();
    expect(screen.queryByText(/Broke here/)).toBeNull();
  });

  it("marks and claims nothing in one that was not read", () => {
    const { container } = mount(refund({ diagnosis: null }));
    expect(screen.getByRole("heading", { name: "Not read yet" })).toBeVisible();
    expect(screen.queryByText("AI reading, not reviewed.")).toBeNull();
    expect(container.querySelector("mark, .here, .red")).toBeNull();
  });

  it("says what the server left out or cut, with the way to all of it", () => {
    const data = answer([
      said(1, "user", "First"),
      said(1, "agent", "Your refund is done.", { broke: true, cut: 40000 }),
      said(9, "user", "Ninth", { omitted_before: 7 }),
      said(9, "agent", "", { steps_unlisted: true }),
      said(10, "user", ""),
    ]);
    mount(data);
    expect(screen.getByText(/^7 turns not shown\./)).toBeVisible();
    expect(screen.getByText("7 turns not shown")).toBeVisible();
    expect(
      screen.getByText(/^The first 40,000 characters are shown\./),
    ).toBeVisible();
    expect(
      screen.getByText(
        /^Any tool calls of this turn are not all listed here\./,
      ),
    ).toBeVisible();
    expect(screen.getByText("The agent sent no words")).toBeVisible();
    expect(screen.getByText("No words in this message")).toBeVisible();
    expect(
      screen.getAllByRole("button", { name: "Open in Observe" }).length,
    ).toBeGreaterThanOrEqual(3);
  });

  it("offers a message whose end was not sent as its beginning, never as all of it", () => {
    const paste = "a long line of the log ".repeat(80);
    const reply = "Your refund is done. ".repeat(80);
    mount(
      answer([
        said(1, "user", paste, { cut: 40000 }),
        said(1, "agent", "Which one?"),
        said(2, "user", "The second"),
        said(2, "agent", reply, { cut: 40000 }),
        said(3, "user", "Refund it"),
        said(3, "agent", "It is done.", { broke: true }),
      ]),
    );
    fireEvent.click(screen.getByRole("button", { name: /^1 earlier turn/ }));
    const first = within(words().querySelector('.ask[data-m="0"]'));
    const note = /^The first 40,000 characters are shown\./;
    expect(first.queryByText(/^All/)).toBeNull();
    expect(first.queryByText(note)).toBeNull();
    fireEvent.click(first.getByText("First 40,000 characters"));
    expect(first.getByText(note)).toBeInTheDocument();
    // A reply says so once it is open, and what opens all of it before.
    fireEvent.click(screen.getByRole("button", { name: /^Turn 2[,:]/ }));
    const second = within(words().querySelector('[data-x="2"]'));
    expect(second.getByText(note)).toBeInTheDocument();
    expect(second.queryByText(/^Whole reply/)).toBeNull();
    expect(second.getByText("First 40,000 characters")).toBeInTheDocument();
  });

  it("says that the agent did not answer where the reply is missing", () => {
    const data = refund();
    data.turns = data.turns.filter((message) => !message.broke);
    mount(data);
    expect(
      screen.getByRole("heading", { level: 4, name: /^Broke here/ }),
    ).toHaveTextContent("Broke here: the agent did not answer");
  });

  it("keeps a moved conversation in sight, with Undo in the same place", () => {
    const onUndo = vi.fn();
    mount(refund(), { moved: { from: "Refund status", onUndo } });
    expect(screen.getByText("Moved out of Refund status")).toBeVisible();
    expect(screen.getByText("The reading itself stays.")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(onUndo).toHaveBeenCalled();
  });

  it("says how a step of the agent itself failed, apart from its tools", () => {
    mount(
      answer([
        said(1, "user", "Go"),
        called(1, "answer", "", "", {
          error: "timed out after 10 s",
          kind: "step",
          step_kind: "turn",
        }),
        said(1, "agent", "Your refund is done.", { broke: true }),
      ]),
    );
    expect(
      screen.getByText("The run itself failed: timed out after 10 s."),
    ).toBeVisible();
    expect(screen.queryByRole("group", { name: /tool call/ })).toBeNull();
  });
});
