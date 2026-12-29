/* eslint-disable react/prop-types -- cards that stand in for the page's */
import React, { useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { beforeEach, describe, expect, it } from "vitest";
import {
  page,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  traceRows,
} from "src/sections/projects/TracesDrawer/__tests__/session.fixture";
import { refund } from "src/sections/projects/TracesDrawer/reading/__tests__/conversations";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { conversationMark } from "../../explore/topic/conversationMark";
import { useRestAhead, useSightAhead } from "../readAhead";
import { serveTopic } from "./topicServer";

// The cards of a topic over the small server: which conversations are read
// before somebody opens one, and when that is taken back.

const IDS = [1, 2, 3, 4].map(SESSION);
const WHAT = { projectId: PROJECT, lens: "want" };

let server;
let topic;
let observers;

function Cards({ opened = null, busy = null }) {
  const box = useRef(null);
  const read = useSightAhead(WHAT, { box, ids: IDS, opened });
  const ahead = useRestAhead(WHAT, read);
  // Something else the page waits for.
  useQuery({
    queryKey: ["busy"],
    queryFn: () => busy.then(() => 1),
    enabled: Boolean(busy),
  });
  return (
    <div ref={box}>
      {IDS.map((id) => (
        <button key={id} type="button" {...conversationMark(id)} {...ahead(id)}>
          {id}
        </button>
      ))}
    </div>
  );
}
const card = (n) => screen.getByRole("button", { name: IDS[n] });
/** Scrolls these cards into sight, or out of it. */
const scroll = (numbers, isIntersecting = true) =>
  act(async () => {
    [...observers].forEach(({ tell, seen }) => {
      const entries = seen
        .filter((el) => numbers.includes(IDS.indexOf(el.textContent)))
        .map((target) => ({ target, isIntersecting }));
      if (entries.length) tell(entries);
    });
  });
const soon = (ms = 900) =>
  act(() => new Promise((resolve) => setTimeout(resolve, ms)));
const asked = (n) => server.words().filter((it) => it === `page 0 of ${n}`);

beforeEach(() => {
  resetApp();
  server = serve({
    sessions: Object.fromEntries(IDS.map((id) => [id, traceRows(2)])),
  });
  topic = serveTopic(
    Object.fromEntries(IDS.map((id) => [id, refund({ unit_id: id })])),
  );
  observers = new Set();
  globalThis.IntersectionObserver = class {
    constructor(tell) {
      this.tell = tell;
      this.seen = [];
      observers.add(this);
    }

    observe(el) {
      this.seen.push(el);
    }

    disconnect() {
      observers.delete(this);
    }
  };
});

describe("the cards in sight", () => {
  it("are read one after the other once the page is quiet, the first three", async () => {
    let done;
    const busy = new Promise((resolve) => {
      done = resolve;
    });
    const letGo = server.hold(page(0, IDS[0]));
    render(<Cards busy={busy} />);
    await scroll([0, 1, 2, 3]);
    await soon();
    // The page still waits for something of its own.
    expect(server.words()).toEqual([]);
    done();
    await waitFor(() => expect(server.words()).toEqual(["page 0 of 0"]));
    await soon();
    // One at a time.
    expect(server.words()).toEqual(["page 0 of 0"]);
    await letGo();
    await waitFor(() =>
      expect(server.words()).toEqual([
        "page 0 of 0",
        "page 0 of 1",
        "page 0 of 2",
      ]),
    );
    await soon();
    expect(server.words()).toHaveLength(3);
    // Each with its reading, once.
    expect(topic.asked("/transcript/").map((it) => it.unit_id)).toEqual(
      IDS.slice(0, 3),
    );
  });

  it("are the only ones, and one that leaves it is taken back", async () => {
    const letGo = server.hold(page(0, IDS[1]));
    render(<Cards />);
    await scroll([1]);
    await waitFor(() => expect(server.words()).toEqual(["page 0 of 1"]));
    await scroll([1], false);
    await letGo();
    await soon();
    expect(server.words()).toEqual(["page 0 of 1"]);
    // Nothing came of it: back in sight it is asked for again.
    await scroll([1]);
    await waitFor(() => expect(asked(1)).toHaveLength(2));
    // What is here is not asked for again.
    await soon();
    await scroll([1], false);
    await scroll([1]);
    await soon();
    expect(server.words()).toHaveLength(2);
  });

  it("wait while a conversation is open", async () => {
    const view = render(<Cards opened={IDS[3]} />);
    await scroll([0, 1, 2]);
    await soon();
    expect(server.words()).toEqual([]);
    view.rerender(<Cards />);
    await scroll([0]);
    await waitFor(() => expect(server.words()).toEqual(["page 0 of 0"]));
  });
});

describe("the card the mouse rests on", () => {
  it("is taken back when the mouse goes on before it came", async () => {
    const letGo = server.hold(page(0, IDS[0]));
    render(<Cards />);
    fireEvent.mouseEnter(card(0));
    await waitFor(() => expect(asked(0)).toHaveLength(1));
    fireEvent.mouseLeave(card(0));
    await letGo();
    await soon();
    fireEvent.mouseEnter(card(0));
    await waitFor(() => expect(asked(0)).toHaveLength(2));
  });

  it("is kept when it is pressed, and when it is in sight anyway", async () => {
    const letGo = server.hold(page(0));
    render(<Cards />);
    fireEvent.mouseEnter(card(3));
    await waitFor(() => expect(asked(3)).toHaveLength(1));
    // The screen comes over the page, and the mouse is no longer on the card.
    fireEvent.pointerDown(card(3));
    fireEvent.mouseLeave(card(3));
    await letGo();
    await soon();
    fireEvent.mouseEnter(card(3));
    await soon();
    expect(asked(3)).toHaveLength(1);
    fireEvent.mouseLeave(card(3));

    const later = server.hold(page(0));
    await scroll([0]);
    await waitFor(() => expect(asked(0)).toHaveLength(1));
    fireEvent.mouseEnter(card(0));
    await soon(300);
    fireEvent.mouseLeave(card(0));
    await later();
    await soon();
    fireEvent.mouseEnter(card(0));
    await soon();
    expect(asked(0)).toHaveLength(1);
  });
});
