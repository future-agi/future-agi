import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  say: vi.fn(),
  turnOf: vi.fn(),
  edit: vi.fn(),
  snack: vi.fn(),
  list: [],
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: h.snack,
  closeSnackbar: vi.fn(),
}));
// How a word is kept has its own tests.
vi.mock("../useVerdicts", () => ({
  default: () => ({
    list: h.list,
    mine: h.list.find((one) => one.mine) ?? null,
    say: h.say,
    turnOf: h.turnOf,
  }),
}));
vi.mock("src/sections/topics/explore/topic/topicEdits", () => ({
  runTopicEdit: h.edit,
}));

import { closeSnackbar } from "notistack";
import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";
import {
  resetTopicLookups,
  useTopicLookupStore,
} from "src/sections/topics/explore/observe/observeTopicColumn";
import { readConversation } from "../../reader/conversationModel";
import { ReaderContext } from "../../reader/readerContext";
import { Themed } from "../../reader/__tests__/Talk";
import SessionReading from "../SessionReading";
import { RIGHT, WRONG } from "../verdictModel";
import { answer, found, long, refund, said, talkOf } from "./conversations";

const word = (name, extra = {}) => ({
  ...WRONG,
  by: { id: name, name },
  mine: false,
  at: "2026-12-26T14:02:00Z",
  ...extra,
});
const act1 = { go: vi.fn(), toWords: vi.fn(), toClaim: vi.fn() };
const REMOVE = "Remove from Refund status";

let client;
let choose;
function Column({ data, wide = true, one = "session", ...props }) {
  const { exchanges, reading } = useMemo(() => talkOf(data), [data]);
  const [choosing, setChoosing] = useState(false);
  const [told, setTold] = useState(false);
  const shared = useMemo(
    () => ({ model: readConversation(exchanges), wide, act: act1 }),
    [exchanges, wide],
  );
  return (
    <ReaderContext.Provider value={shared}>
      <SessionReading
        projectId="p1"
        reading={reading}
        at={1}
        exchanges={exchanges}
        total={exchanges.length}
        wide={wide}
        one={one}
        can
        choosing={choosing}
        onChoosing={setChoosing}
        told={told}
        onTold={setTold}
        register={(take) => {
          choose = take;
        }}
        onOver={h.over}
        say={h.speak}
        {...props}
      />
      <button type="button">Elsewhere</button>
    </ReaderContext.Provider>
  );
}
Column.propTypes = {
  data: PropTypes.object,
  wide: PropTypes.bool,
  one: PropTypes.string,
};
const ui = (data, props) => (
  <MemoryRouter>
    <QueryClientProvider client={client}>
      <Themed>
        <Column data={data} {...props} />
      </Themed>
    </QueryClientProvider>
  </MemoryRouter>
);
const mount = (data, props) => {
  const page = render(ui(data, props));
  return {
    ...page,
    again: (more) => page.rerender(ui(data, { ...props, ...more })),
  };
};
const claim = () => document.querySelector(".claimed");
const button = (name) => screen.getByRole("button", { name });
const maybe = (name) => screen.queryByRole("button", { name });

beforeEach(() => {
  vi.clearAllMocks();
  h.list = [];
  h.over = vi.fn();
  h.speak = vi.fn();
  client = new QueryClient();
  resetTopicLookups();
});

describe("what the reading says", () => {
  it("names the turn that broke in red only where something bears it out", () => {
    const place = () => button("Broke in turn 1");
    const { unmount } = mount(refund());
    expect(place()).toHaveClass("red");
    unmount();
    const quotes = [{ text: "Is it really done?", turn: 2 }];
    mount(refund({ diagnosis: found({ quotes }) }));
    expect(place()).not.toHaveClass("red");
  });

  it("stands first in the column: what broke, where, wanted and outcome", () => {
    mount(refund());
    expect(
      screen.getByRole("heading", { name: "Refund claimed too early" }),
    ).toBeVisible();
    expect(claim()).toHaveTextContent(
      "The agent said the refund was done while it was still pending.",
    );
    expect(claim()).toHaveTextContent("Broke in turn 1");
    expect(claim()).toHaveTextContent("Wanted Refund a double charge.");
    expect(claim()).toHaveTextContent(
      "Outcome Unresolved. User asked again and corrected the agent. Frustrated.",
    );
    const topic = screen.getByRole("link", { name: "Refund status" });
    expect(topic.getAttribute("href")).toContain("/topics/want/t1");
    // It is laid over the words at the same time.
    expect(h.over).toHaveBeenLastCalledWith(
      expect.objectContaining({ brokeAt: 0 }),
      false,
    );
  });

  it("takes what it laid over the words away with itself", () => {
    const { unmount } = mount(refund());
    unmount();
    expect(h.over).toHaveBeenLastCalledWith(null);
  });

  it("leads to the turn that broke, and with a letter to the words", () => {
    mount(refund());
    fireEvent.click(button("Broke in turn 1"));
    expect(act1.go).toHaveBeenCalledWith(0, "reply");
    fireEvent.click(button(/^Quote A, Agent, turn 1, where it broke:/), {
      detail: 1,
    });
    expect(act1.toWords).toHaveBeenCalledWith("A", { mouse: true });
  });

  it("leads from a name or a number of its sentence to where that stands", () => {
    const sentence = "Agent said $49.90 was refunded in turn 1";
    mount(
      answer(
        [
          said(1, "user", "Refund my $49.90 please"),
          said(1, "agent", "Your refund is done."),
          said(2, "user", "Really?"),
          said(2, "agent", "Yes."),
        ],
        { diagnosis: found({ sentence }) },
      ),
    );
    fireEvent.click(button("$49.90"));
    expect(act1.toWords).toHaveBeenCalledWith("d0", { mouse: false });
    fireEvent.click(button("turn 1"));
    expect(act1.go).toHaveBeenCalledWith(0, "reply");
  });

  it("leaves Wanted out where the user's first words beside it say the same", () => {
    const wanted = "I was charged twice, please refund one";
    const data = refund({ diagnosis: found({ wanted }) });
    const { again } = mount(data);
    expect(claim()).not.toHaveTextContent("Wanted");
    again({ wide: false });
    expect(claim()).toHaveTextContent("Wanted I was charged twice");
  });

  it("holds More of how the user took it in its own row", () => {
    mount(refund());
    fireEvent.click(button("More on how the user took it"));
    expect(screen.getByText(/Frustrated by the/)).toBeVisible();
    fireEvent.click(button("Less on how the user took it"));
    expect(screen.queryByText(/Frustrated by the/)).toBeNull();
  });

  it("offers the turns that are not loaded where a quote was not found", () => {
    const onLoadAll = vi.fn();
    const quotes = [{ text: "Words from much later", turn: 1 }];
    mount(refund({ diagnosis: found({ quotes }) }), { total: 40, onLoadAll });
    expect(claim()).toHaveTextContent(
      "Quote A: not found in the 2 turns loaded: “Words from much later” Load all",
    );
    fireEvent.click(button("Load all"));
    expect(onLoadAll).toHaveBeenCalled();
  });

  it("is laid over the words but not shown while labels are answered", () => {
    mount(refund(), { hidden: true });
    expect(claim()).toBeNull();
    expect(h.over).toHaveBeenLastCalledWith(
      expect.objectContaining({ brokeAt: 0 }),
      false,
    );
  });
});

describe("whether it is so", () => {
  it("is asked beside the line that says nobody checked it", () => {
    mount(refund());
    expect(claim()).toHaveTextContent("AI reading, not reviewed.");
    const group = screen.getByRole("group", {
      name: "Is the AI's reading right?",
    });
    fireEvent.click(within(group).getByRole("button", { name: "Right" }));
    expect(h.say).toHaveBeenCalledWith(RIGHT);
    expect(h.speak).toHaveBeenCalledWith("AI reading, found right by you.");
    // A press of the mouse needs no way back but the same press.
    expect(h.snack).not.toHaveBeenCalled();
  });

  it("is taken back by the same press", () => {
    h.list = [{ ...RIGHT, by: null, mine: true, at: "2026-12-26T14:02:00Z" }];
    mount(refund());
    expect(button("Right")).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(button("Right"));
    expect(h.say).toHaveBeenCalledWith(null);
  });

  it("is answered with R and W only while the focus is in the reading", () => {
    mount(refund());
    fireEvent.keyDown(document.body, { key: "r" });
    fireEvent.keyDown(button("Elsewhere"), { key: "w" });
    expect(h.say).not.toHaveBeenCalled();
    const inside = button("Broke in turn 1");
    fireEvent.keyDown(inside, { key: "w", metaKey: true });
    fireEvent.keyDown(inside, { key: "w", repeat: true });
    expect(h.say).not.toHaveBeenCalled();
    fireEvent.keyDown(inside, { key: "w" });
    expect(h.say).toHaveBeenCalledWith(WRONG);
    // A letter is quickly pressed by mistake.
    const [said1, { action, autoHideDuration }] = h.snack.mock.calls[0];
    expect(said1).toBe("Reading marked wrong");
    expect(autoHideDuration).toBeGreaterThanOrEqual(10000);
    // The focus stands on the answer that was given, not on what had it.
    expect(button("Wrong")).toHaveFocus();
    render(action("s1"));
    fireEvent.click(button("Undo"));
    expect(h.say).toHaveBeenLastCalledWith(null);
  });

  it("keeps the way back of the newest letter alone", () => {
    h.snack.mockReturnValueOnce("s1");
    mount(refund());
    const inside = button("Broke in turn 1");
    fireEvent.keyDown(inside, { key: "w" });
    expect(closeSnackbar).not.toHaveBeenCalled();
    fireEvent.keyDown(inside, { key: "r" });
    expect(closeSnackbar).toHaveBeenCalledWith("s1");
    expect(button("Right")).toHaveFocus();
  });

  it("is not asked of somebody who may only read, who sees the answers", () => {
    h.list = [word("Asha", { nothing_broke: true })];
    mount(refund(), { can: false });
    expect(claim()).toHaveTextContent("Asha: wrong, nothing broke.");
    expect(maybe("Right")).toBeNull();
    expect(maybe(/^Remove/)).toBeNull();
    // Nothing broke, by the newest word: no way leads to a turn that did.
    expect(maybe(/^Broke in turn/)).toBeNull();
    fireEvent.keyDown(button(/^Quote A/), { key: "r" });
    expect(h.say).not.toHaveBeenCalled();
  });

  it("is not asked where the words are gone", () => {
    mount(refund({ turns: [] }));
    expect(claim()).toHaveTextContent("Refund claimed too early");
    expect(maybe("Right")).toBeNull();
  });

  it("takes one press more for what is right, asked in the column", () => {
    h.list = [word("me", { mine: true })];
    mount(refund());
    const where = screen.getByRole("group", { name: "What is right?" });
    fireEvent.click(
      within(where).getByRole("button", { name: "Nothing broke" }),
    );
    expect(h.say).toHaveBeenCalledWith({ ...WRONG, nothing_broke: true });
    // The same place for another reason: the turn it names, by its own count.
    fireEvent.click(
      within(where).getByRole("button", { name: "Other reason" }),
    );
    expect(h.say).toHaveBeenLastCalledWith({ ...WRONG, turn: 1 });
  });

  it("asks nothing more once the place is known, or where nothing broke", () => {
    h.list = [word("me", { mine: true, nothing_broke: true })];
    const { unmount } = mount(refund());
    expect(screen.queryByRole("group", { name: "What is right?" })).toBeNull();
    unmount();
    h.list = [word("me", { mine: true })];
    mount(refund({ diagnosis: found({ failure_present: false }) }));
    expect(screen.queryByRole("group", { name: "What is right?" })).toBeNull();
  });

  it("takes another turn from the list, and keeps the reading's own number of it", async () => {
    h.list = [word("me", { mine: true })];
    h.turnOf.mockResolvedValue(7);
    mount(long(6, 2));
    fireEvent.click(button("Another turn"));
    expect(claim()).toHaveTextContent(
      "Which turn? Choose it in the list below.",
    );
    await act(() => choose(4));
    // The fifth turn on the screen, found by its trace.
    expect(h.turnOf).toHaveBeenCalledWith("t-5");
    expect(h.say).toHaveBeenCalledWith({ ...WRONG, turn: 7 });
  });

  it("saves nothing where that turn is not known, and says so", async () => {
    h.list = [word("me", { mine: true })];
    h.turnOf.mockResolvedValue(null);
    mount(long(6, 2));
    fireEvent.click(button("Another turn"));
    await act(() => choose(4));
    expect(h.say).not.toHaveBeenCalled();
    expect(h.snack).toHaveBeenCalledWith(expect.stringMatching(/^Not saved/), {
      variant: "error",
    });
  });

  it("offers no turn of a recorded call, which is one trace", () => {
    h.list = [word("me", { mine: true })];
    mount(
      answer([
        said(1, "user", "Hello"),
        said(1, "agent", "Hi, who is calling?"),
        said(1, "user", "Ana"),
        said(1, "agent", "Your refund is done."),
      ]),
      { one: "call" },
    );
    expect(maybe("Another turn")).toBeNull();
    expect(button("Nothing broke")).toBeVisible();
  });
});

describe("a reading somebody found wrong", () => {
  it("has no red any more, and names the person's place", () => {
    h.list = [word("Asha", { turn: 2 })];
    mount(refund());
    expect(claim()).toHaveAttribute("data-wrong");
    expect(claim()).toHaveTextContent("Asha: wrong, broke in turn 2.");
    fireEvent.click(button("Broke in turn 2, by Asha"));
    expect(act1.go).toHaveBeenCalledWith(1, "reply");
    const over = h.over.mock.calls.at(-1)[0];
    expect(over.quotes.every((quote) => !quote.red)).toBe(true);
    expect(claim()).toHaveTextContent(
      "Still counted there until it is removed.",
    );
  });
});

describe("the topic, and the way out of it", () => {
  it("is left by the opener's own way where it has one", async () => {
    const run = vi.fn().mockResolvedValue(true);
    const { again } = mount(refund(), {
      removal: { run, movedFrom: null, onUndo: null },
    });
    await act(async () => fireEvent.click(button(REMOVE)));
    expect(run).toHaveBeenCalledWith(refund().unit_id);
    const onUndo = vi.fn();
    again({ removal: { run, movedFrom: "Refund status", onUndo } });
    expect(claim()).toHaveTextContent("Removed from Refund status.");
    await act(async () => fireEvent.click(button("Undo")));
    expect(onUndo).toHaveBeenCalled();
  });

  it("says that the removal, or its undo, is on its way, and takes one press", async () => {
    const answers = [];
    const slow = () => vi.fn(() => new Promise((done) => answers.push(done)));
    const run = slow();
    const { again } = mount(refund(), {
      removal: { run, movedFrom: null, onUndo: null },
    });
    fireEvent.click(button(REMOVE));
    const removing = button("Removing from Refund status");
    expect(removing).toHaveTextContent("Removing…");
    fireEvent.click(removing);
    expect(run).toHaveBeenCalledTimes(1);
    await act(async () => answers.pop()());
    const onUndo = slow();
    again({ removal: { run, movedFrom: "Refund status", onUndo } });
    fireEvent.click(button("Undo"));
    fireEvent.click(button("Undoing…"));
    expect(onUndo).toHaveBeenCalledTimes(1);
    await act(async () => answers.pop()());
    expect(button("Undo")).toBeVisible();
  });

  it("is not left where the page is of another topic than the reading's", () => {
    const removal = { run: vi.fn(), movedFrom: null, onUndo: null };
    const { again } = mount(refund(), {
      removal: { ...removal, topicId: "t9" },
    });
    expect(maybe(/^Remove/)).toBeNull();
    expect(screen.getByRole("link", { name: "Refund status" })).toBeVisible();
    again({ removal: { ...removal, topicId: "t1" } });
    expect(button(REMOVE)).toBeVisible();
  });

  it("is left from Observe by the reading's own topic", async () => {
    const { reading } = talkOf(refund());
    const { again } = mount(refund(), { reading });
    await act(async () => fireEvent.click(button(REMOVE)));
    const [{ projectId, lens, body, message, lasting, onDone, onUndone }] =
      h.edit.mock.calls[0];
    expect([projectId, lens]).toEqual(["p1", "want"]);
    expect(body).toEqual({ op: "move_session", unit_ids: [refund().unit_id] });
    expect(message).toMatch(/^Removed from Refund status\./);
    expect(lasting).toBe(true);
    act(() => onDone());
    expect(claim()).toHaveTextContent("Removed from Refund status.");
    // Read again after the removal, it has no topic in this grouping; put
    // back, it stands there before the next reading says so.
    again({ reading: { ...reading, topic: null } });
    act(() => onUndone());
    expect(button(REMOVE)).toBeVisible();
    expect(claim()).toHaveTextContent("Topic Refund status");
  });

  it("is the one of the grouping one came from, beside those of the others, which Remove leaves", () => {
    const entry = (lens, id, name) => ({ lens, topic_id: id, name });
    useTopicLookupStore.setState({
      entries: {
        [`p1:${refund().unit_id}`]: [
          entry("want", "t1", "Refund status"),
          entry("short", "t5", "Said it was done"),
          entry("feel", null, "Other"),
        ],
      },
    });
    // The groupings have the names the project gave them.
    client.setQueryData(topicsKeys.config("p1"), {
      lenses: [{ id: "short", name: "Where our agent fails" }],
    });
    const says = () => claim().querySelector("dl");
    const { unmount } = mount(refund());
    expect(says()).toHaveTextContent(
      "Topic Refund status (What users want)RemoveAlso in Said it was done (Where our agent fails)",
    );
    expect(
      screen.getByRole("link", { name: "Said it was done" }),
    ).toHaveAttribute("href", expect.stringContaining("t5"));
    expect(screen.getAllByRole("button", { name: /^Remove/ })).toHaveLength(1);
    expect(button(REMOVE)).toHaveAccessibleDescription(
      "Moves this session out of Refund status (What users want). Its other topics and the reading stay.",
    );
    unmount();
    // Opened from the other one that stands first, and that is what is left.
    const topic = { id: "t5", name: "Said it was done", lens: "short" };
    mount(refund({ topic }));
    expect(says()).toHaveTextContent(
      "Topic Said it was done (Where our agent fails)RemoveAlso in Refund status (What users want)",
    );
    expect(button("Remove from Said it was done")).toBeVisible();
  });
});

describe("one column", () => {
  it("is a line under the bar that opens in place", () => {
    mount(refund(), { wide: false, barred: true });
    expect(claim()).toBeNull();
    const bar = button("Refund claimed too early");
    expect(bar).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(bar);
    const told = document.querySelector(".told");
    expect(told).toHaveTextContent("Broke in turn 1");
    // The longer words at once, and the question last.
    expect(told).toHaveTextContent("Frustrated by the wait.");
    expect(within(told).getByRole("button", { name: "Right" })).toBeVisible();
  });
});
