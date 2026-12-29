/* eslint-disable react/prop-types -- a card that stands in for the page's */
import React, { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  app,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  showsSession,
  TRACE,
  traceRow,
  traceRows,
} from "src/sections/projects/TracesDrawer/__tests__/session.fixture";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import {
  found,
  refund,
} from "src/sections/projects/TracesDrawer/reading/__tests__/conversations";
import { serveTopic, TOPIC } from "../../../conversation/__tests__/topicServer";
import { useRestAhead } from "../../../conversation/readAhead";
import TopicTranscript from "../TopicTranscript";

const copied = vi.hoisted(() => vi.fn());
vi.mock("src/utils/utils", async (original) => ({
  ...(await original()),
  copyToClipboard: copied,
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
vi.mock("src/sections/topics/explore/observe/useTopicsReadable", () => ({
  useTopicsReadable: () => ({ readable: true, asking: false, unit: app.unit }),
}));

// A conversation of a topic in the real session screen, over a small server:
// that everything the topic page hands over arrives there. What the page hands
// over is tested with the page (LiveTopicDetail).

const A = SESSION(1);
const B = SESSION(2);
const C = SESSION(3);
const RANGE = {
  start: "2026-12-01T00:00:00.000Z",
  end: "2026-12-08T00:00:00.000Z",
};
const PLAN = { fix: "Wait for it.", endedBadly: "", onOpen: vi.fn() };

/** What the AI made of a session of two turns. */
const readingOf = (id, extra) =>
  refund({
    unit_id: id,
    topic: { id: TOPIC, name: "Refund status", lens: "want" },
    exchanges: [1, 2].map((turn) => ({
      turn,
      started_at: `2026-12-01T10:00:0${turn}Z`,
      latency_ms: 500,
      trace_id: TRACE(turn),
      trace_url: null,
    })),
    ...extra,
  });
const words = (reply) => [
  traceRow(0, { input: "I was charged twice, refund one.", output: reply }),
  traceRow(1, {
    input: "It is not on my card. Is it really done?",
    output: "Yes, it is done.",
  }),
];
const readings = {
  [A]: readingOf(A),
  [B]: readingOf(B, { diagnosis: found({ title: "Wrong order cancelled" }) }),
  [C]: readingOf(C, {
    outcome: "resolved",
    diagnosis: found({ failure_present: false, broke_turn: null, quotes: [] }),
  }),
};

let server;
let topic;
let handed;
const one = (props) => (
  <TopicTranscript
    projectId={PROJECT}
    lens="want"
    topicId={TOPIC}
    topicName="Refund status"
    range={RANGE}
    canEdit
    {...handed}
    {...props}
  />
);
const mount = (props = {}) => render(one({ id: A, ...props }));
const box = () => screen.getByTestId("session-screen");
const button = (name) => within(box()).getByRole("button", { name });
const press = (name) => fireEvent.click(button(name));
const key = (name) => fireEvent.keyDown(box(), { key: name });
const turn = (n) =>
  box().querySelector(
    `[data-testid="session-trace"][data-trace-index="${n - 1}"]`,
  );
const wordsStand = () => waitFor(() => expect(turn(1)).toBeInTheDocument());

beforeEach(() => {
  resetApp();
  app.unit = "sessions";
  server = serve({
    sessions: {
      [A]: words("Good news! Your refund is done. Anything else?"),
      [B]: words("Your refund is done."),
      [C]: traceRows(2),
    },
  });
  topic = serveTopic(readings);
  handed = {
    open: vi.fn(),
    close: vi.fn(),
    onRemove: vi.fn().mockResolvedValue(true),
    onUndo: vi.fn(),
    fixPlan: PLAN,
  };
});

describe("a conversation opened from its topic", () => {
  it("says what broke and where, with its place in the topic's list", async () => {
    mount();
    expect(
      await within(box()).findByRole("heading", {
        name: "Refund claimed too early",
      }),
    ).toBeVisible();
    await waitFor(() =>
      expect(turn(1).querySelector(".here")).toHaveTextContent("Broke here"),
    );
    expect(button(/^Session 1 of 3/)).toBeVisible();
    expect(button("Fix plan")).toBeVisible();
    // One way to a dataset, the screen's own.
    expect(
      within(box()).getAllByRole("button", { name: /Add to dataset/ }),
    ).toHaveLength(1);
    // Its words come by one way only.
    expect(topic.asked("/transcript/").every((it) => it.words === false)).toBe(
      true,
    );
  });

  it("goes on to the next one, which was read ahead", async () => {
    mount();
    await wordsStand();
    await waitFor(() => expect(server.words()).toContain("page 0 of 1"));
    press("Next");
    await showsSession(B);
    expect(
      await within(box()).findByRole("heading", {
        name: "Wrong order cancelled",
      }),
    ).toBeVisible();
    expect(button(/^Session 2 of 3/)).toBeVisible();
    // The address follows once somebody rests on it.
    await waitFor(() => expect(handed.open).toHaveBeenLastCalledWith(B, ""));
    key("j");
    await showsSession(C);
    expect(button("Next")).toBeDisabled();
    key("k");
    await showsSession(B);
    expect(server.words().filter((it) => it === "page 0 of 1")).toHaveLength(1);
    // The list is the topic's own: the server looks for no neighbours.
    expect(server.words().some((it) => it.startsWith("beside"))).toBe(false);
  });

  it("keeps Wrong, and takes it back", async () => {
    mount();
    fireEvent.click(
      await within(box()).findByRole("button", { name: "Wrong" }),
    );
    await waitFor(() => expect(topic.said).toHaveLength(1));
    expect(topic.said[0]).toMatchObject({
      unit_id: A,
      verdict: "wrong",
      nothing_broke: false,
    });
    expect(button("Wrong")).toHaveAttribute("aria-pressed", "true");
    expect(await within(box()).findByText("What is right?")).toBeVisible();
    press("Wrong");
    await waitFor(() => expect(topic.said).toHaveLength(2));
    expect(topic.said[1]).toMatchObject({ unit_id: A, verdict: null });
    expect(button("Wrong")).toHaveAttribute("aria-pressed", "false");
  });

  it("asks for another turn at the row of turns in one column, only while it asks", async () => {
    const width = window.innerWidth;
    window.innerWidth = 700;
    try {
      mount();
      const find = (name) => within(box()).findByRole("button", { name });
      fireEvent.click(await find("Wrong"));
      fireEvent.click(await find("Another turn"));
      // Nothing lies over the row, which asks and can be left again.
      expect(box().querySelector(".told")).toBeNull();
      const rail = box().querySelector(".rail");
      const pick = () =>
        within(rail).queryByRole("button", { name: /^It broke in turn 2/ });
      expect(rail).toHaveTextContent("Which one broke?");
      expect(pick()).toBeVisible();
      fireEvent.click(within(rail).getByRole("button", { name: "Cancel" }));
      expect(rail).not.toHaveTextContent("Which one broke?");
      expect(pick()).toBeNull();
    } finally {
      window.innerWidth = width;
    }
  });

  it("moves it out of the topic, with Undo in the same place", async () => {
    const page = mount();
    fireEvent.click(
      await within(box()).findByRole("button", {
        name: "Remove from Refund status",
      }),
    );
    expect(handed.onRemove).toHaveBeenCalledWith({ unit_id: A });
    page.rerender(one({ id: A, moved: { [A]: "edit-1" } }));
    expect(
      await within(box()).findByText(/^Removed from Refund status/),
    ).toBeVisible();
    // No plan of a topic it is no longer in.
    expect(
      within(box()).queryByRole("button", { name: "Fix plan" }),
    ).toBeNull();
    press("Undo");
    expect(handed.onUndo).toHaveBeenCalledWith(A);
  });

  it("opens the topic's list from its place, and one of it", async () => {
    mount();
    await wordsStand();
    fireEvent.click(
      await within(box()).findByRole("button", { name: /^Session 1 of 3/ }),
    );
    const list = await screen.findByRole("group", {
      name: /^Conversations of this topic/,
    });
    await waitFor(() =>
      expect(within(list).getByText("Wrong order cancelled")).toBeVisible(),
    );
    fireEvent.click(within(list).getByText("Wrong order cancelled"));
    await showsSession(B);
    expect(
      screen.queryByRole("group", { name: /^Conversations of this topic/ }),
    ).toBeNull();
  });

  it.each([["in the list"], ["in the words beside it"]])(
    "keeps the chosen part and its conversation with Escape %s",
    async (where) => {
      mount();
      await wordsStand();
      fireEvent.click(
        await within(box()).findByRole("button", { name: /^Session 1 of 3/ }),
      );
      const list = await screen.findByRole("group", {
        name: /^Conversations of this topic/,
      });
      fireEvent.click(
        await within(list).findByRole("button", { name: "Unresolved 2" }),
      );
      const line = () => list.querySelector('[data-line][tabindex="0"]');
      await waitFor(() =>
        expect(list.querySelectorAll("[data-line]")).toHaveLength(2),
      );
      fireEvent.keyDown(line(), { key: "ArrowDown" });
      await showsSession(B);
      fireEvent.keyDown(where === "in the list" ? line() : box(), {
        key: "Escape",
      });
      expect(
        screen.queryByRole("group", { name: /^Conversations of this topic/ }),
      ).toBeNull();
      await showsSession(B);
      expect(button(/^Session 2 of 2 unresolved/)).toHaveFocus();
    },
  );

  it("tells the address the chosen part with its conversation, and a link holds both", async () => {
    mount();
    await wordsStand();
    fireEvent.click(
      await within(box()).findByRole("button", { name: /^Session 1 of 3/ }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Resolved 1" }));
    // The first of that part stands beside the list.
    await showsSession(C);
    await waitFor(() =>
      expect(handed.open).toHaveBeenLastCalledWith(C, "resolved"),
    );
    key("Escape");
    press("Copy link");
    const link = new URL(copied.mock.calls.at(-1)[0]).searchParams;
    expect(link.get("example")).toBe(C);
    expect(link.get("only")).toBe("resolved");
  });

  it("counts as opened what was in sight for a second", async () => {
    mount();
    await wordsStand();
    const opened = () =>
      JSON.parse(localStorage.getItem(`insights-opened:${TOPIC}`) ?? "[]");
    expect(opened()).toEqual([]);
    await waitFor(() => expect(opened()).toEqual([A]));
  });

  it("opens at the turn a link names", async () => {
    // Words with a height, so that there is a place to go to.
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(600);
    mount({ trace: TRACE(2) });
    await waitFor(() =>
      expect(turn(2)).toHaveAttribute("data-selected", "true"),
    );
  });

  it("has a run's words and reading from its one answer", async () => {
    app.unit = "runs";
    serveTopic({ [TRACE(1)]: readingOf(TRACE(1), { unit: "runs" }) });
    mount({ id: TRACE(1), unitOne: "run" });
    await wordsStand();
    expect(turn(1)).toHaveTextContent("I was charged twice");
    expect(
      await within(box()).findByRole("heading", {
        name: "Refund claimed too early",
      }),
    ).toBeVisible();
    expect(server.words()).toEqual([]);
    press("Add to dataset");
    await waitFor(() =>
      expect(app.dataset?.selectedTraces).toEqual([TRACE(1)]),
    );
  });
});

describe("a card the mouse rests on", () => {
  function Card() {
    const [id, open] = useState(null);
    const ahead = useRestAhead({ projectId: PROJECT, lens: "want" });
    return (
      <>
        <button type="button" onClick={() => open(A)} {...ahead(A)}>
          A card
        </button>
        {id && one({ id })}
      </>
    );
  }

  it("has its words asked for once, before it is opened", async () => {
    render(<Card />);
    const card = screen.getByRole("button", { name: "A card" });
    fireEvent.mouseEnter(card);
    await waitFor(() => expect(server.words()).toEqual(["page 0 of 0"]));
    await waitFor(() => expect(topic.asked("/transcript/")).toHaveLength(1));
    await act(async () => fireEvent.click(card));
    await wordsStand();
    expect(server.words().filter((it) => it === "page 0 of 0")).toHaveLength(1);
    expect(
      topic.asked("/transcript/").filter((it) => it.unit_id === A),
    ).toHaveLength(1);
  });
});
