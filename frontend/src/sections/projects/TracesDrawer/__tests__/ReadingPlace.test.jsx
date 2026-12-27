import React, { useRef } from "react";
import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const part = vi.hoisted(() => ({ broken: false }));
vi.mock("../reading/SessionReading", () => ({
  default: ({ reading, wide }) => {
    if (part.broken) throw new Error("no such chunk");
    return <h2>{`${reading.unitId} ${wide ? "two" : "one"}`}</h2>;
  },
}));

import { ReaderContext } from "../reader/readerContext";
import ReadingPlace, { useLaid, useWelcome } from "../ReadingPlace";

const mount = async (props, wide = true) => {
  const page = render(
    <ReaderContext.Provider value={{ wide }}>
      <div data-testid="column">
        <ReadingPlace {...props} />
      </div>
    </ReaderContext.Provider>,
  );
  await act(async () => {});
  return page;
};
const column = () => screen.getByTestId("column");
const READING = { unitId: "u1" };

beforeEach(() => {
  part.broken = false;
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("the place of the reading", () => {
  it("is no place at all without one: no gap, no word", async () => {
    await mount({ reading: null, held: true, waiting: false });
    expect(column()).toBeEmptyDOMElement();
  });

  it("is held with grey lines while one that is known of is on its way", async () => {
    await mount({ reading: null, held: true, waiting: true });
    expect(screen.getByTestId("reading-held")).toHaveAttribute("aria-hidden");
    expect(column()).toHaveTextContent("");
  });

  it("is not held where nobody knows of one", async () => {
    await mount({ reading: null, held: false, waiting: true });
    expect(column()).toBeEmptyDOMElement();
  });

  it("has the reading once it and what draws it are there", async () => {
    await mount({ reading: READING, held: true });
    expect(await screen.findByText("u1 two")).toBeVisible();
    expect(screen.queryByTestId("reading-held")).toBeNull();
  });

  it("is empty where what draws it could not be loaded, and nothing is said", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    part.broken = true;
    await mount({ reading: READING, held: true });
    await vi.waitFor(() => expect(column()).toBeEmptyDOMElement());
  });
});

describe("a reading that comes after the words", () => {
  const section = document.createElement("section");
  document.body.append(section);
  const mountWelcome = (props) =>
    renderHook(
      (now) => {
        const box = useRef(section);
        box.current.matches = () => now.busy;
        return useWelcome({ id: "u1", column: box, late: true, ...now });
      },
      { initialProps: { busy: false, reading: null, ...props } },
    );
  // The mouse comes to this place of the screen, or is told to be there still.
  const mouseAt = (x) => fireEvent.mouseMove(section, { screenX: x });
  const wait = (ms) => act(() => vi.advanceTimersByTime(ms));

  it("waits while a hand is at work in the column it steps into", () => {
    vi.useFakeTimers();
    const hook = mountWelcome({ busy: true });
    mouseAt(1);
    mouseAt(2);
    hook.rerender({ busy: true, reading: READING });
    [3, 4, 5].forEach((x) => {
      wait(1500);
      mouseAt(x);
    });
    expect(hook.result.current).toBeNull();
    // It has left.
    hook.rerender({ busy: false, reading: READING });
    wait(250);
    expect(hook.result.current).toBe(READING);
    // From then on it is there: what changes in it is shown at once.
    const next = { ...READING, verdicts: [] };
    hook.rerender({ busy: true, reading: next });
    expect(hook.result.current).toBe(next);
  });

  it("does not wait for a mouse that only lies there after the click", () => {
    vi.useFakeTimers();
    const hook = mountWelcome({ busy: true });
    // The screen slid under it: the browser tells its place, and no move.
    mouseAt(7);
    mouseAt(7);
    hook.rerender({ busy: true, reading: READING });
    wait(250);
    expect(hook.result.current).toBe(READING);
  });

  it("comes a moment after the last move of a hand that stays there", () => {
    vi.useFakeTimers();
    const hook = mountWelcome({ busy: true });
    mouseAt(1);
    mouseAt(2);
    hook.rerender({ busy: true, reading: READING });
    wait(1500);
    expect(hook.result.current).toBeNull();
    wait(1000);
    expect(hook.result.current).toBe(READING);
  });

  it("waits for nothing where it was there from the start", () => {
    const hook = mountWelcome({ busy: true, reading: READING, late: false });
    expect(hook.result.current).toBe(READING);
  });

  const mountLaid = (drawn) => {
    const keep = vi.fn((change) => change());
    const inSight = vi.fn(() => [3, 4]);
    const hook = renderHook(
      (now) => useLaid({ id: "a", drawn, inSight, keep, ...now }),
      { initialProps: {} },
    );
    return { hook, keep, inSight };
  };
  // What is said of these turns: a mark each, and `broke` with the line above.
  const overOf = (marked, broke = null) => ({
    turns: new Map(
      marked.map((index) => [
        index,
        {
          marks: new Map([[1, [{ q: "done", n: "A", red: true }]]]),
          callMarks: new Map(),
          here: index === broke ? { message: 1, notes: [] } : null,
          answers: false,
          above: null,
        },
      ]),
    ),
  });
  const over = overOf([3, 4, 9]);

  it("only tints the turns that are in sight, until somebody goes there", async () => {
    const { hook, keep } = mountLaid(true);
    await act(async () => hook.result.current.lay(over));
    // The turn one reads is held in its place while it is laid over.
    expect(keep).toHaveBeenCalledTimes(1);
    expect(hook.result.current.over).toBe(over);
    expect([...hook.result.current.soft]).toEqual([3, 4]);
    act(() => hook.result.current.meet(3));
    expect([...hook.result.current.soft]).toEqual([4]);
    // The next one, as when a page arrives, changes nothing of that.
    const next = overOf([3, 4, 9, 12]);
    await act(async () => hook.result.current.lay(next));
    expect(hook.result.current.over).toBe(next);
    expect([...hook.result.current.soft]).toEqual([4]);
    expect(keep).toHaveBeenCalledTimes(1);
  });

  it("moves nothing either where its row told a part and the answer the rest", async () => {
    // From a topic: what the row knows was laid over before the words came.
    const { hook, keep } = mountLaid(false);
    const row = overOf([3]);
    await act(async () => hook.result.current.lay(row, true));
    expect(hook.result.current).toMatchObject({ over: row, soft: null });
    hook.rerender({ drawn: true });
    // The answer says where it broke: in a turn that is in sight.
    const whole = overOf([3, 4], 4);
    await act(async () => hook.result.current.lay(whole));
    expect(keep).toHaveBeenCalledTimes(1);
    // What was laid over in full stays as it is.
    expect([...hook.result.current.soft]).toEqual([4]);
  });

  it("is laid over in full where the words are not drawn yet", async () => {
    const { hook, keep } = mountLaid(false);
    await act(async () => hook.result.current.lay(over));
    expect(hook.result.current).toMatchObject({ over, soft: null });
    expect(keep).not.toHaveBeenCalled();
  });

  it("is of the conversation that is open, never of the one before", async () => {
    const { hook } = mountLaid(false);
    await act(async () => hook.result.current.lay(over));
    hook.rerender({ id: "b" });
    expect(hook.result.current).toMatchObject({ over: null, soft: null });
  });
});

describe("what draws the words", () => {
  const folder = resolve(
    process.cwd(),
    "src/sections/projects/TracesDrawer/reader",
  );
  const files = readdirSync(folder).filter((name) => /\.jsx?$/.test(name));
  const sourceOf = (name) => readFileSync(resolve(folder, name), "utf8");

  it("knows nothing of the reading, which is loaded only with the first one", () => {
    expect(files.length).toBeGreaterThan(8);
    files.forEach((name) => {
      const imported = [...sourceOf(name).matchAll(/from "([^"]+)"/g)].map(
        ([, from]) => from,
      );
      expect(imported.filter((from) => /reading\//.test(from))).toEqual([]);
    });
  });

  it("has no word of the AI in it that a screen without a reading could show", () => {
    files.forEach((name) => {
      const code = sourceOf(name)
        .replace(/\/\*[\s\S]*?\*\//g, "")
        .replace(/^\s*\/\/.*$/gm, "");
      expect(code).not.toMatch(/["'`>][^"'`<\n]*\bAI\b/);
    });
  });
});
