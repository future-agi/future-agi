import React from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const copied = vi.hoisted(() => vi.fn());
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/utils", async (original) => ({
  ...(await original()),
  copyToClipboard: copied,
}));

import { readingOver } from "../../reading/readingModel";
import {
  answer,
  called,
  found,
  long,
  refund,
  said,
  talkOf,
} from "../../reading/__tests__/conversations";
import { pointedAt } from "../ReaderParts";
import { Talk, Themed } from "./Talk";

// One turn of the conversation, with and without something said of it.

const words = () => document.querySelector(".talk");
const says = (el) => el.textContent.replace(/\[…\]\n?/g, "").trim();

// `read: false` draws the words alone. `change` makes of the turns what the
// session query gives.
function mount(data, { read = true, home, change, ...props } = {}) {
  const { exchanges: all, reading } = talkOf(data);
  const exchanges = change ? all.map(change) : all;
  const over = read ? readingOver(exchanges, reading) : null;
  const at = over?.brokeAt ?? null;
  const show = (more = {}) => (
    <Themed>
      <Talk
        exchanges={exchanges}
        over={over}
        home={home === undefined && at !== null ? at + 1 : home ?? null}
        {...props}
        {...more}
      />
    </Themed>
  );
  const page = render(show());
  return {
    ...page,
    exchanges,
    over,
    again: (more) => page.rerender(show(more)),
  };
}

afterEach(() => {
  vi.clearAllMocks();
});

describe("a turn without a reading", () => {
  it("says when it was, how long it took and what it cost, and leads to its trace", () => {
    const onTurn = vi.fn();
    mount(refund(), {
      read: false,
      onTurn,
      change: (one) => ({ ...one, cost: 0.0056, tokens: 3408 }),
    });
    const [first, second] = document.querySelectorAll(".turn");
    expect(first.querySelector(".facts").textContent).toMatch(
      // In the browser's own language: "9:00:00 AM" or "09:00:00".
      /^\d{1,2}:\d\d:\d\d(\s[AP]M)? 1\.2 s 3,408 tokens \$0\.0056$/,
    );
    expect(first).toHaveAccessibleName(
      /^Turn 1 of 2, \d{1,2}:\d\d(\s[AP]M)?$/,
    );
    fireEvent.click(within(second).getByRole("button", { name: "Open trace" }));
    expect(onTurn).toHaveBeenCalledWith("trace", 1);
    fireEvent.click(
      within(second).getByRole("button", {
        name: "Copy the trace ID of turn 2",
      }),
    );
    expect(copied).toHaveBeenCalledWith("t-2");
    fireEvent.click(
      within(second).getByRole("button", { name: "Copy link to turn 2" }),
    );
    expect(onTurn).toHaveBeenCalledWith("link", 1);
  });

  it("leaves out what is 0 or was not recorded", () => {
    mount(refund(), {
      read: false,
      change: (one) => ({
        ...one,
        startedAt: null,
        latencyMs: 0,
        cost: 0,
        tokens: null,
      }),
    });
    expect(document.querySelector(".facts")).toBeNull();
  });

  it("holds nothing red, no letter and no word of the AI", () => {
    const { container } = mount(refund(), { read: false });
    expect(container.querySelector(".red, .fn, .q, .here, .bk")).toBeNull();
    expect(container.textContent).not.toMatch(/broke|reading|\bAI\b/i);
  });

  it("gives what was sent to Copy, whatever is folded", () => {
    mount(refund(), { read: false });
    fireEvent.click(
      screen.getAllByRole("button", { name: "Copy the reply" })[0],
    );
    expect(copied).toHaveBeenCalledWith(
      "Good news! Your refund is done. Anything else?",
    );
  });
});

describe("what failed is said without a click", () => {
  const session = (extra) => (one) => ({
    ...one,
    messages: one.messages.filter((message) => message.role !== "tool"),
    ...(one.index === 0 ? extra : { toolCount: 0 }),
  });

  it("names the tool that failed, or only how many did", () => {
    const line = (extra) => {
      const { unmount } = mount(refund(), {
        read: false,
        change: session(extra),
      });
      const text = says(document.querySelector(".turn .calls"));
      unmount();
      return text;
    };
    const failed = { toolCount: 2, failedToolCount: 1 };
    expect(line({ ...failed, failedTools: ["refund.status"] })).toBe(
      "2 tool calls, refund.status failed",
    );
    expect(line({ ...failed, failedTools: [] })).toBe("2 tool calls, 1 failed");
    expect(
      line({ toolCount: null, failedToolCount: null, failedTools: [] }),
    ).toBe("Tool calls");
  });

  it("says that the run failed, and why where that is known", () => {
    const { unmount } = mount(refund(), {
      read: false,
      change: session({ failure: "timed out after 10 s" }),
    });
    expect(
      screen.getByText("The run failed: timed out after 10 s."),
    ).toBeVisible();
    unmount();
    mount(refund(), { read: false, change: session({ failure: "" }) });
    expect(screen.getByText("The run failed.")).toBeVisible();
  });

  it("says that no reply was recorded where the user asked for one", () => {
    mount(answer([said(1, "user", "Hello?")]), { read: false });
    expect(screen.getByText("No reply was recorded.")).toBeVisible();
  });

  it("shows no line where there was no call", () => {
    mount(refund(), { read: false, change: session({ toolCount: 0 }) });
    expect(document.querySelector(".calls")).toBeNull();
  });
});

describe("the calls of a turn", () => {
  it("stand open before the reply that broke, and are read as a pair", () => {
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

  it("are one closed line without a reading, which opens the list", () => {
    mount(refund(), { read: false });
    expect(screen.queryByRole("group", { name: "1 tool call" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "1 tool call" }));
    expect(screen.getByRole("group", { name: "1 tool call" })).toBeVisible();
  });

  it("are not counted where only some of them came, and say where the rest is", () => {
    const onTurn = vi.fn();
    const listed = answer([
      said(1, "user", "Refund it"),
      called(1, "refund.create", '{"order": 7}', "pending"),
      called(1, "refund.status", '{"order": 7}', "", { error: "HTTP 503" }),
      said(1, "agent", "Your refund is done."),
    ]);
    mount(listed, {
      read: false,
      onTurn,
      change: (one) => ({ ...one, toolCount: null, failedToolCount: null }),
    });
    const line = screen.getByRole("button", {
      name: "Tool calls, refund.status failed",
    });
    expect(screen.queryByText(/more tool calls than are listed/)).toBeNull();
    fireEvent.click(line);
    expect(
      screen.getByRole("group", { name: "Tool calls, refund.status failed" }),
    ).toBeVisible();
    const note = screen.getByText(/^This turn may hold more tool calls than/);
    expect(words()).not.toHaveTextContent(/2 tool calls/);
    fireEvent.click(within(note).getByRole("button", { name: "Open trace" }));
    expect(onTurn).toHaveBeenCalledTimes(1);
  });

  it("of a whole recorded call are not read as those of one of its turns", () => {
    const onTurn = vi.fn();
    mount(answer([said(1, "user", "Hello"), said(1, "agent", "Hello.")]), {
      read: false,
      shares: true,
      onTurn,
      change: (one) => ({ ...one, toolCount: null, failedToolCount: null }),
    });
    const note = screen.getByText(
      /^This turn may hold tool calls that are not listed here\./,
    );
    expect(screen.queryByRole("button", { name: "Tool calls" })).toBeNull();
    fireEvent.click(within(note).getByRole("button", { name: "Open trace" }));
    expect(onTurn).toHaveBeenCalledWith("trace", 0);
  });

  it("and the messages of a long call that were left out are told without a reading", () => {
    const talk = answer([said(1, "user", "Bye"), said(1, "agent", "Bye.")]);
    const change = (one) => ({ ...one, omittedBefore: 12 });
    const { unmount } = mount(talk, { read: false, shares: true, change });
    expect(
      screen.getByText("12 messages before this are not shown here."),
    ).toBeVisible();
    unmount();
    mount(talk, {
      read: false,
      change: (one) => ({ ...one, omittedBefore: 1 }),
    });
    expect(
      screen.getByText("1 turn before this is not shown here."),
    ).toBeVisible();
  });

  it("say once that a tool failed again and again for one reason", () => {
    const look = (k, error) =>
      called(1, "orders.lookup", `{"id": ${k}}`, "ok", error && { error });
    const calls = Array.from({ length: 20 }, (_, k) =>
      look(k, k % 4 === 1 ? "HTTP 503" : k === 6 && "not found"),
    );
    mount(
      answer([
        said(1, "user", "Refund it"),
        ...calls,
        said(1, "agent", "Your refund is done."),
      ]),
    );
    const tools = within(words()).getByRole("group", {
      name: "20 tool calls, orders.lookup failed",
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

  it("say how a step of the agent itself failed apart from its tools", () => {
    mount(
      answer([
        said(1, "user", "Fix it"),
        called(1, "run", "{}", "ok"),
        called(1, "planner", "", "", {
          error: "timed out after 10 s",
          kind: "step",
          step_kind: "planner",
        }),
        said(1, "agent", "Your refund is done."),
      ]),
    );
    expect(screen.getByRole("group", { name: "1 tool call" })).toBeVisible();
    expect(
      screen.getByText(/^The step planner .*failed: timed out after 10 s\.$/),
    ).toBeVisible();
  });
});

describe("what a message may do", () => {
  it("shows other markup as its characters and loads nothing", () => {
    const evil =
      'Look: <img src="https://x.invalid/a.png"> ![pic](https://x.invalid/b.png) [go](javascript:alert(1)) [ok](https://a.invalid)\n\n<script>alert(1)</script>';
    const { container } = mount(
      answer([
        said(1, "user", "<b>Hi</b>"),
        said(1, "agent", `${evil}\n\nYour refund is done.`),
      ]),
    );
    expect(container.querySelector("script, img")).toBeNull();
    // The user's words are never read as markup.
    expect(words().querySelector(".bub").textContent).toBe("<b>Hi</b>");
    expect(words()).toHaveTextContent("[image: pic]");
    const link = screen.getByRole("link", { name: "ok" });
    expect(link).toHaveAttribute("rel", "noopener noreferrer nofollow");
    expect(
      screen.queryByRole("link", { name: "go" })?.getAttribute("href"),
    ).toBeFalsy();
  });

  it("can't pose as one of the screen's own parts", () => {
    const { container } = mount(
      answer([
        said(1, "user", "Hi"),
        said(
          1,
          "agent",
          '<reader-letter data-v="A"></reader-letter><h4 class="what">Broke here</h4>\n\nYour refund is done.',
        ),
      ]),
    );
    expect(container.querySelectorAll(".what")).toHaveLength(1);
    expect(container.querySelectorAll(".talk .fn")).toHaveLength(1);
  });

  it("sets each text in its own direction", () => {
    mount(
      answer([
        said(1, "user", "أين طلبي؟"),
        said(1, "agent", "1. مرحبا\n2. شكرا\n\nYour refund is done."),
      ]),
    );
    expect(words().querySelector(".bub")).toHaveAttribute("dir", "auto");
    expect(words().querySelector("ol")).toHaveAttribute("dir", "rtl");
    expect(words().querySelector(".what [dir]")).toHaveAttribute("dir", "ltr");
  });

  it("sets pasted code as code, and wraps no line an arrow points into", () => {
    const trace =
      'Traceback (most recent call last):\n  File "a.py", line 3\n    x = 1 +\n          ^\nSyntaxError: no';
    mount(
      answer([
        said(1, "user", `It fails:\n\n${trace}\n\nwhy?`),
        said(1, "agent", "Your refund is done."),
      ]),
    );
    const bubble = words().querySelector(".bub");
    const box = within(bubble).getByRole("group", { name: "Code" });
    expect(box.textContent).toBe(`${trace}\n`);
    expect(box).toHaveAttribute("dir", "ltr");
    // Sign for sign what was typed.
    expect(bubble.textContent).toBe(`It fails:\n\n${trace}\n\nwhy?`);
    expect(box.firstChild).toHaveStyle({ minWidth: "11ch" });
    expect(pointedAt("a = 1;\nb = 2;")).toBe(0);
    expect(pointedAt("long line here\n  ^^^\nx\n^")).toBe(14);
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
  });

  it("says what was cut, with the way to all of it", () => {
    mount(
      answer([
        said(1, "user", "Go on"),
        said(1, "agent", "Your refund is done.", { cut: 40000 }),
      ]),
    );
    expect(words()).toHaveTextContent("The first 40,000 characters are shown.");
  });

  it("says that a preview is one", () => {
    mount(refund(), {
      read: false,
      change: (one) => ({ ...one, unavailable: ["output"] }),
    });
    expect(
      screen.getAllByText(
        "The full message could not be loaded. This is a shortened preview.",
      ),
    ).toHaveLength(2);
  });
});

describe("folding", () => {
  const steps = Array.from(
    { length: 59 },
    (_, k) => `${k + 1}. A step that takes a few words to write down, ${k + 1}`,
  ).join("\n");
  const quote = (text) => ({
    diagnosis: found({ quotes: [{ text, turn: 1 }] }),
  });

  it("folds a long reply around its quotes and names what it folds", () => {
    mount(
      answer(
        [
          said(1, "user", "List a hundred"),
          said(1, "agent", `Here:\n\n${steps}`),
        ],
        quote("write down, 30"),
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
    fireEvent.click(within(reply).getByRole("button", { name: /^Items 1 to/ }));
    expect(items[1]).not.toHaveAttribute("hidden");
    expect(items[1]).toHaveAttribute("value", "2");
    const hidden = () =>
      [...reply.querySelectorAll("li")].some((item) => item.hidden);
    fireEvent.click(
      within(words()).getByRole("button", { name: /^Whole reply/ }),
    );
    expect(hidden()).toBe(false);
    fireEvent.click(
      within(words()).getByRole("button", { name: "Fold the reply" }),
    );
    expect(hidden()).toBe(true);
  });

  it("folds what stands before the first quoted words, also in a short reply", () => {
    const errors = Array.from(
      { length: 5 },
      (_, k) =>
        `${k + 1}. Mistake number ${k + 1}: ${"what is wrong with it. ".repeat(6)}`,
    );
    const text = `These are the mistakes:\n\n${errors.join("\n")}\n\nThe code:\n\n\`\`\`\nvalue = first(line)\n\`\`\``;
    const sides = [
      said(1, "user", "Why does it fail?"),
      said(1, "agent", text),
    ];
    const folded = () =>
      within(words().querySelector(".reply"))
        .queryAllByRole("button", { expanded: false })
        .map(says);
    const { unmount } = mount(answer(sides, quote("value = first(line)")));
    // What stands right before them stays.
    expect(folded()).toEqual(["Items 1 to 4"]);
    expect(screen.getByText("These are the mistakes:")).toBeVisible();
    expect(screen.getByText("The code:")).toBeVisible();
    unmount();
    // Nothing folds where the quoted words come first.
    mount(answer(sides, quote("These are the mistakes")));
    expect(folded()).toEqual([]);
  });

  it("opens the fold in which the words stand that one goes to", () => {
    const at = {};
    mount(
      answer(
        [
          said(1, "user", "List a hundred"),
          said(1, "agent", `Here:\n\n${steps}`),
        ],
        quote("write down, 30"),
      ),
      { at },
    );
    const item = document.querySelector("li[value='30']");
    // Somebody folded it by hand: the quote's own words never fold.
    expect(item).not.toHaveAttribute("hidden");
    const far = document.querySelector("li[value='2']");
    expect(far).toHaveAttribute("hidden");
    const fold = document.querySelector(`[data-fold="${far.dataset.hide}"]`);
    expect(fold).toHaveTextContent(/^Items 1 to/);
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
          said(1, "agent", `\`\`\`python\n${code.join("\n")}\n\`\`\``),
        ],
        quote("value_150 = 149"),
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
    const line = block.querySelector('[data-n="150"]');
    expect(line).toHaveTextContent("value_150 = 149");
    expect(line.querySelector("mark.red")).not.toBeNull();
    // The quoted line is read whole, the others run on.
    expect(block.querySelectorAll(".ln.whole")).toHaveLength(1);
    expect(line).toHaveClass("whole");
  });

  it("says in one line what a folded reply holds", () => {
    mount(long(6, 2));
    const folded = words().querySelector('[data-x="4"] .folded');
    expect(folded).toHaveTextContent(/^Folded: Answer 4\. It goes on/);
    expect(folded.querySelector(".size")).toHaveTextContent(/words$/);
    fireEvent.click(folded);
    expect(words().querySelector('[data-x="4"] .reply.open')).not.toBeNull();
  });
});

describe("a reading laid over the words", () => {
  it("marks the words that broke in red, with their letter and the line above", () => {
    mount(refund());
    const reply = document.querySelector("#turn-1 .reply");
    expect(reply).toHaveClass("broke");
    expect(
      within(reply).getByRole("heading", { name: "Broke here" }),
    ).toBeVisible();
    expect(reply.querySelector("mark.red")).toHaveTextContent("Your refund is");
    expect(
      within(reply).getByRole("button", { name: /^Quote A/ }),
    ).toBeVisible();
  });

  it("only tints them where they were in sight when it came", () => {
    const { again, over } = mount(refund(), { home: null, over: null });
    const reply = () => document.querySelector("#turn-1 .reply");
    // What takes room in it: letters are not drawn there, the sign hangs in
    // the margin.
    const shape = () => {
      const copy = reply().cloneNode(true);
      copy.querySelectorAll(".fn, .sign").forEach((el) => el.remove());
      return [...copy.querySelectorAll("p, li, button")].map(
        (el) => el.textContent,
      );
    };
    const before = shape();
    again({ over, soft: new Set([0, 1]) });
    expect(reply().querySelector("mark.red")).not.toBeNull();
    // No line above it, and nothing opened.
    expect(document.querySelector(".here")).toBeNull();
    expect(document.querySelector(".tools")).toBeNull();
    expect(document.querySelector("#turn-1")).toHaveClass("soft");
    expect(
      within(reply()).getByRole("button", { name: "Broke here" }),
    ).toHaveClass("sign");
    expect(shape()).toEqual(before);
    // Once somebody goes there all of it is shown.
    again({ over, soft: new Set([1]) });
    expect(
      within(reply()).getByRole("heading", { name: "Broke here" }),
    ).toBeVisible();
  });

  it("leaves the line of what was left out where it stands when it comes", () => {
    const { again, over } = mount(refund(), {
      home: null,
      over: null,
      change: (one, k) => ({ ...one, omittedBefore: k ? 0 : 12 }),
    });
    const line = screen.getByText("12 turns before this are not shown here.");
    again({ over, soft: new Set([0, 1]) });
    expect(line).toBeVisible();
  });

  it("stands where the reply would be when there is none", () => {
    const data = refund();
    data.turns = data.turns.filter(
      ({ turn, role }) => turn !== 1 || role !== "agent",
    );
    mount(data);
    expect(document.querySelector("#turn-1 .here")).toHaveTextContent(
      "Broke here: the agent did not answer",
    );
    expect(screen.queryByText("No reply was recorded.")).toBeNull();
  });
});

describe("drawing again", () => {
  it("draws no turn anew that nothing changed for", () => {
    const { exchanges, again } = mount(long(6, 2), { read: false });
    const kept = document.querySelector("#turn-3 .reply p");
    const next = [
      ...exchanges,
      { ...exchanges[5], index: 6, traceId: "t-7", messages: [] },
    ];
    again({ exchanges: next });
    expect(document.querySelector("#turn-3 .reply p")).toBe(kept);
  });
});
