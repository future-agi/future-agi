import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { noOf, placeOf, turnName } from "./readerModel";
import { tidy } from "./readerText";
import { inWords } from "./readerWords";

// Where the reader stands in the words: opening on the break, going to a
// turn or a quote, which turn is being read, and keeping the words still
// under the eye when something above them unfolds. All of it measures the
// page and writes to it before it is painted, so nothing is seen to jump.
//
// The break stands still. In two columns "Broke here" always lands at the
// same height, about a quarter of the way down, and all else is laid around
// it: with J, J, J the words that broke change in place and the eye does not
// search. Above it stands the question, more of the reply before it, and
// earlier turns as far as they fit whole; what is left stays white only where
// the conversation begins there. In one column the claim comes first and
// nothing moves.

const BAR = 48;
const STUCK = 36;
const LINE = 22;
const BUBBLE = 16;
const TOP = 20;
const EARLIER_LINE = 18;
const EARLIER_TURN = 40;
const MOST_EARLIER = 12;
const FAR = 4000;
// With every reply open a long conversation comes in as one scrolls: so many
// turns at a time, while they are still this far out of sight, above not
// before the scroll has come to rest or they are close. Turns far away leave
// again, for what a page costs to draw grows with everything that is in it.
const NEXT_TURNS = 4;
const AHEAD = 1400;
const CLOSE = 500;
const REST = 200;
const AWAY = 3000;
const MOST_FAR = 16;

export const isLow = () =>
  typeof window !== "undefined" &&
  Boolean(window.matchMedia?.("(max-height: 480px)")?.matches);
const isCalm = () =>
  Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches);

/** The height at which "Broke here" stands in a drawer this high. */
export const stillAt = (height) =>
  Math.round(Math.max(176, Math.min(264, height * 0.27))) - BAR;

/**
 * Where the break lands: `spot` from the top of the words, given how far down
 * its first quoted words end (`need`). Where they would fall below the lower
 * edge the block moves up until they are there, at most until "Broke here" is
 * the first line. `lines`: how many the reply before the break may have.
 */
export function placeBreak({ height, room, need }) {
  const at = stillAt(height);
  const spot = Math.max(16, Math.min(at, room - BAR - need));
  return { spot, give: at - spot };
}

const topOf = (el) => el.getBoundingClientRect().top;
const bottomOf = (el) => el.getBoundingClientRect().bottom;

/** Lights a quote and its letter at both ends. */
export function light(root, v) {
  root?.querySelectorAll("[data-v]").forEach((el) => {
    el.toggleAttribute("data-lit", v !== null && el.dataset.v === v);
  });
}

function flash(el) {
  if (!el) return;
  el.removeAttribute("data-flash");
  // Read, so the browser starts the flash anew.
  void el.offsetWidth;
  el.setAttribute("data-flash", "");
}

/**
 * `root` is the reader's element, `view` what is open in the conversation and
 * `setView` changes it; `kept` is where this conversation keeps its place
 * while the drawer is open, `startAt` a turn a link opened, `say` tells a
 * screen reader where a jump ended.
 */
export default function useReaderPlace({
  root,
  model,
  wide,
  view,
  setView,
  told,
  setTold,
  kept,
  startAt,
  say,
}) {
  const [reading, setReading] = useState(
    () => kept.reading || startAt || model.home || 1,
  );
  const [, draw] = useState(0);
  const now = useRef(reading);
  const pending = useRef(
    startAt
      ? { kind: "turn", n: startAt, jump: true }
      : kept.top === undefined && kept.carry,
  );
  // The turn a jump went to, and the place it ended at: it stays lit until
  // one scrolls on. `first`: nobody has scrolled since the opening.
  const aim = useRef(null);
  const again = useRef(null);
  const comesBack = useRef(kept.top !== undefined);
  const settling = useRef(comesBack.current ? null : { tries: 0 });
  const frame = useRef(0);
  const from = useRef(null);
  const filling = useRef(null);
  const filled = useRef(0);
  const scrolledAt = useRef(-Infinity);
  const soon = () => {
    if (!view.all) return;
    cancelAnimationFrame(filled.current);
    filled.current = requestAnimationFrame(() => filling.current());
  };
  useLayoutEffect(
    () => () => {
      cancelAnimationFrame(filled.current);
      cancelAnimationFrame(frame.current);
    },
    [],
  );

  const find = (selector) => root.current?.querySelector(selector) ?? null;
  const box = (n) => find(`#turn-${n}`);
  const scroller = useCallback(() => {
    if (isLow()) return root.current;
    return root.current?.querySelector(wide ? ".talk" : ".sheet") ?? null;
  }, [root, wide]);

  // What has to stand still: "Broke here"; in a conversation without a break
  // the reply the reading quotes, else the last.
  const stand = () => {
    if (!wide || isLow() || model.unread || !model.turns.length) return null;
    const turn = box(model.home);
    return (
      turn?.querySelector(".here") ?? turn?.querySelector(".reply") ?? null
    );
  };

  // How many lines a message of the user may have: half as many before the
  // break, where it is context. The question of the turn that broke gets
  // what is left above "Broke here", so that it stays on the screen.
  const rowsOf = (ask, n) => {
    if (!wide || n < model.home) return 4;
    if (n > model.home || isLow() || !model.brokeAt) return 8;
    const turn = box(n);
    const here = turn?.querySelector(".here");
    if (!here || topOf(here) < topOf(ask)) return 8;
    const besides = topOf(here) - topOf(turn) - ask.offsetHeight;
    const still = stillAt(root.current.clientHeight);
    const free = still - BUBBLE - besides - BUBBLE - 24;
    return Math.max(2, Math.min(8, Math.floor(free / LINE)));
  };

  // Cuts the long messages of the user by the height they are drawn in, and
  // says on the way to the rest which quotes it hides.
  const cutLong = () => {
    const asks = [...(root.current?.querySelectorAll(".talk .ask") ?? [])]
      .map((ask) => ({ ask, bubble: ask.querySelector(".bub") }))
      .filter((one) => one.bubble);
    asks.forEach((one) => {
      const n = Number(one.ask.closest(".turn").dataset.x);
      one.rows = rowsOf(one.ask, n);
      one.long = one.bubble.scrollHeight - BUBBLE > one.rows * LINE + LINE + 4;
    });
    asks.forEach(({ ask, bubble, rows, long }) => {
      ask.toggleAttribute("data-long", long);
      ask.toggleAttribute("data-cut", long && !("whole" in ask.dataset));
      bubble.style.setProperty("--rows", rows);
    });
    asks.forEach(({ ask, bubble }) => {
      const label = ask.querySelector(".hides");
      if (!label) return;
      const end = bottomOf(bubble) - 30;
      const hidden = ask.hasAttribute("data-cut")
        ? [...bubble.querySelectorAll(".q[data-v]:not(.door)")].filter(
            (el) => bottomOf(el) > end,
          )
        : [];
      const names = [...new Set(hidden.map((el) => el.dataset.v))];
      label.textContent = names.length
        ? `, with ${names.length > 1 ? "quotes" : "quote"} ${inWords(names)}`
        : "";
    });
  };

  const headroom = () => {
    if (isLow()) return 12;
    if (wide) return 14;
    return BAR + STUCK + (find(".rail")?.offsetHeight ?? 0) + 16;
  };
  const upper = () => topOf(isLow() || !wide ? root.current : scroller());
  // Scrolls until `el` stands under the bars, `below` px further down.
  const bring = (el, { jump = false, below = 0 } = {}) => {
    const sc = scroller();
    const top = Math.max(
      0,
      Math.min(
        sc.scrollHeight - sc.clientHeight,
        sc.scrollTop + topOf(el) - upper() - headroom() - below,
      ),
    );
    const near = Math.abs(top - sc.scrollTop) < FAR;
    // Turns that come in on the way would move the place it goes to.
    const grows = view.all && find(".run");
    const smooth = !jump && near && !grows && !isCalm();
    if (sc.scrollTo) sc.scrollTo({ top, behavior: smooth ? "smooth" : "auto" });
    else sc.scrollTop = top;
    return top;
  };

  const read = (n) => {
    if (n === now.current) return;
    now.current = n;
    setReading(n);
  };

  // Which turn is being read: the one at the height where "Broke here"
  // stands, as far as there is anything above it.
  const look = () => {
    const sc = scroller();
    if (!sc) return;
    kept.top = sc.scrollTop;
    const claim = find(".claim");
    if (!wide && !isLow() && claim) {
      const gone = bottomOf(claim) <= topOf(root.current) + BAR + STUCK + 1;
      find(".stuck")?.toggleAttribute("data-on", gone);
    }
    const N = model.turns.length;
    if (!N || !sc.clientHeight) return;
    const still = stillAt(root.current.clientHeight);
    const line = wide
      ? topOf(sc) + (isLow() ? 56 : 40 + Math.min(sc.scrollTop, still - 40))
      : bottomOf(find(".rail") ?? sc) + 56;
    const turns = [...root.current.querySelectorAll(".turn")];
    let n = Number(turns.find((el) => bottomOf(el) > line)?.dataset.x || N);
    const end = sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 4;
    if (end && sc.scrollTop > 60) n = N;
    if (aim.current && Math.abs(aim.current.top - sc.scrollTop) < 4) {
      n = aim.current.n;
    }
    read(n);
    // Where the turn being read stands: with it one finds the place again
    // when fewer turns are drawn, and in the other layout, where a turn is
    // higher or lower: how much of it has gone by.
    const turn = turns.find((el) => Number(el.dataset.x) === n);
    kept.at = turn ? topOf(turn) - topOf(sc) : undefined;
    const by = turn ? upper() + headroom() - topOf(turn) : 0;
    kept.part = by > 0 ? by / (bottomOf(turn) - topOf(turn) || 1) : 0;
    const { first, top } = aim.current ?? {};
    kept.still = Boolean(first) && Math.abs(top - sc.scrollTop) < 4;
  };

  // Lays everything around the line at which the break stands. Adding an
  // earlier turn needs another drawing: then this goes on after it.
  const settle = () => {
    const sc = scroller();
    const col = find(".talk > .col");
    const here = stand();
    if (!sc) return;
    if (col) {
      col.style.paddingTop = "";
      col.style.minHeight = "";
      col.style.setProperty("--lead", 1);
    }
    sc.scrollTop = 0;
    cutLong();
    let top = 0;
    let give = 0;
    if (here && sc.clientHeight) {
      const y = (edge) => edge - topOf(sc) + sc.scrollTop;
      const quote = here.parentElement.querySelector(".q");
      const need = quote ? Math.max(0, bottomOf(quote) - topOf(here)) : 72;
      const place = placeBreak({
        height: root.current.clientHeight,
        room: sc.clientHeight,
        need,
      });
      give = place.give;
      const free = () => place.spot - y(topOf(here));
      if (find(".folded.prior") && free() >= EARLIER_LINE) {
        const more = Math.floor(free() / EARLIER_LINE);
        col.style.setProperty("--lead", Math.min(4, 1 + more));
      }
      const state = settling.current;
      const lowest = Math.min(...view.shown);
      if (state.trying === lowest && free() < 0) {
        state.trying = null;
        state.full = true;
        setView((was) => ({
          ...was,
          shown: new Set([...was.shown].filter((n) => n !== lowest)),
        }));
        return;
      }
      if (
        !state.full &&
        lowest > 1 &&
        state.tries < MOST_EARLIER &&
        free() >= EARLIER_TURN
      ) {
        state.tries += 1;
        state.trying = lowest - 1;
        setView((was) => ({
          ...was,
          shown: new Set(was.shown).add(lowest - 1),
        }));
        return;
      }
      const left = Math.round(free());
      top = Math.max(0, -left);
      col.style.paddingTop = `${TOP + Math.max(0, left)}px`;
      col.style.minHeight = `${top + sc.clientHeight}px`;
      sc.scrollTop = top;
    }
    settling.current = null;
    kept.give = give;
    kept.style = col?.getAttribute("style") ?? "";
    aim.current = { n: model.home, top, first: true };
    look();
  };

  // ---- What waits for the next drawing ----
  const arrive = (el, n, options) => {
    const still = n === model.home ? stand() : null;
    aim.current = {
      n,
      top: still
        ? bring(still, {
            ...options,
            below: stillAt(root.current.clientHeight) - 16 - (kept.give ?? 0),
          })
        : bring(el, options),
    };
    read(n);
    flash(el);
  };
  const run = {
    turn(wait) {
      const turn = box(wait.n);
      if (!turn) return true;
      const reply = turn.querySelector(".here") ?? turn.querySelector(".reply");
      arrive(wait.at === "reply" && reply ? reply : turn, wait.n, wait);
      const x = model.turns[wait.n - 1];
      const goal = wait.focus ? find(wait.focus) : turn;
      // A line or a turn that takes the focus says its own name: only where
      // the focus stays is the place said here.
      if (goal === document.activeElement) say(turnName(model, x));
      if (goal) goal.focus({ preventScroll: true });
      else pending.current = { kind: "focus", focus: wait.focus };
      return true;
    },
    quote(wait) {
      const e = placeOf(model, wait.v);
      const { index, x: n, role } = e.msg;
      const el = find(`[data-m="${index}"] .q[data-v="${wait.v}"]`);
      const bubble = el?.closest(".ask[data-cut]")?.querySelector(".bub");
      const hidden = bubble && bottomOf(el) > bottomOf(bubble);
      const folded = el?.closest("[hidden], .folded");
      if ((!el || hidden || folded) && !wait.tried) {
        // Its words are in a part that is folded: that part opens.
        wait.tried = true;
        const line = Boolean(folded?.matches(".folded"));
        setView((was) => ({
          ...was,
          open: hidden ? was.open : new Set(was.open).add(n),
          whole:
            hidden || (folded && !line)
              ? new Set(was.whole).add(index)
              : was.whole,
        }));
        return false;
      }
      if (!el) return run.turn({ n });
      const sc = scroller();
      const view1 = (wide ? sc : root.current).getBoundingClientRect();
      const turn = box(n);
      const out =
        topOf(el) < view1.top + headroom() || bottomOf(el) > view1.bottom - BAR;
      if (out) {
        // The turn stands at the top when its words are then on the screen,
        // else the words themselves do.
        const fits =
          bottomOf(el) - topOf(turn) <= view1.height - headroom() - BAR;
        aim.current = {
          n,
          top: fits ? bring(turn) : bring(el, { below: 72 }),
        };
      }
      // A name of the sentence has no letter: its turn takes the focus.
      const letter = find(`[data-m="${index}"] .fn[data-v="${wait.v}"]`);
      const own = wait.mouse ? turn : letter ?? turn;
      const goal = wait.focus ? find(wait.focus) : own;
      goal?.focus({ preventScroll: true });
      // In a wide table or a long line of code the words may stand to the
      // right of what is in sight.
      const end = letter ?? el;
      const side = end.closest(".md-scroll, pre");
      if (side) {
        const s = side.getBoundingClientRect();
        const l = end.getBoundingClientRect();
        if (l.right > s.right - 8 || l.left < s.left) {
          side.scrollLeft += l.left - s.left - s.width / 2;
        }
      }
      light(root.current, wait.v);
      root.current
        .querySelectorAll(`.q[data-v="${wait.v}"]`)
        .forEach((one) => flash(one));
      // The line of the turns the arrows are on has these words in its name,
      // a letter in the words has not.
      if (!wait.focus) {
        const who = { user: "User", agent: "Agent", tool: "Tool" }[role];
        say(`Turn ${noOf(model, n)}, ${who}: ${tidy(e.q)}`);
      }
      return true;
    },
    // From the words back to the claim. In one column it may have scrolled
    // away: then it opens in place, and the words one came from stand just
    // under it.
    claim(wait) {
      const letter = find(
        wait.inPlace
          ? `.told .fn[data-v="${wait.v}"]`
          : `.claim [data-v="${wait.v}"]:not(.door)`,
      )?.closest("button");
      if (wait.inPlace && from.current?.el) {
        const under =
          bottomOf(find(".told")) + 12 - (topOf(from.current.el) - LINE);
        if (under > 0) scroller().scrollTop -= under;
      }
      if (!letter) return true;
      flash(letter);
      (wait.back ?? letter).focus({ preventScroll: true });
      if (wide) letter.scrollIntoView?.({ block: "nearest" });
      // Both ends stay lit, though the focus may be on neither.
      light(root.current, wait.v);
      return true;
    },
    // The drawer went from two columns to one, or back: the turn being read
    // stands under the bars, or as much of it has gone by as before.
    carry({ n, part }) {
      const turn = box(n);
      if (!turn) return true;
      const gone = part * (bottomOf(turn) - topOf(turn));
      aim.current = { n, top: bring(turn, { jump: true, below: -gone }) };
      look();
      return true;
    },
    // What is to have the focus was not drawn yet.
    focus(wait) {
      find(wait.focus)?.focus({ preventScroll: true });
      return true;
    },
    // Something opened or folded above the words being read: they stay where
    // they were.
    keep(wait) {
      const el = find(wait.anchor);
      const moved = el ? topOf(el) - wait.top : 0;
      if (moved) {
        scroller().scrollTop += moved;
        if (aim.current) {
          const { n, top } = aim.current;
          aim.current = { n, top: top + moved };
        }
      }
      if (wait.focus) find(wait.focus)?.focus({ preventScroll: true });
      if (wait.show && el && topOf(el) < topOf(scroller()) + headroom()) {
        bring(el, { jump: true });
      }
      look();
      return true;
    },
  };

  useLayoutEffect(() => {
    if (settling.current) {
      settle();
      if (settling.current) return;
    } else cutLong();
    const wait = pending.current;
    if (wait) {
      pending.current = null;
      if (!run[wait.kind](wait)) pending.current = wait;
    }
    soon();
  });

  // Coming back to a conversation finds the same place.
  useLayoutEffect(() => {
    const sc = scroller();
    if (!comesBack.current || !sc) return;
    const { top, at, still } = kept;
    if (kept.style) find(".talk > .col")?.setAttribute("style", kept.style);
    sc.scrollTop = top;
    const turn = at === undefined ? null : box(now.current);
    const off = turn ? topOf(turn) - topOf(sc) - at : 0;
    if (off) sc.scrollTop += off;
    aim.current = { n: now.current, top: sc.scrollTop, first: still };
    look();
    // Only when the conversation is opened.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // The drawer changed its size, or its letters arrived: the break is put in
  // its place again, but only while nobody has scrolled.
  const settleAgain = () => {
    const sc = scroller();
    const first = aim.current?.first;
    if (!first || !sc || Math.abs(aim.current.top - sc.scrollTop) > 4) return;
    settling.current = { tries: MOST_EARLIER, full: true };
    draw((n) => n + 1);
  };
  again.current = settleAgain;
  useLayoutEffect(() => {
    let live = true;
    document.fonts?.ready?.then(() => live && again.current());
    if (typeof ResizeObserver === "undefined") return () => (live = false);
    let size = null;
    const observer = new ResizeObserver(([entry]) => {
      const next = `${Math.round(entry.contentRect.width)}x${Math.round(entry.contentRect.height)}`;
      if (size && size !== next) again.current();
      size = next;
    });
    observer.observe(root.current);
    return () => {
      live = false;
      observer.disconnect();
    };
  }, [root]);

  const wait = (what, change) => {
    pending.current = what;
    if (change) setView(change);
    draw((n) => n + 1);
  };
  const revealed = (was, n) => {
    if (was.shown.has(n)) return was.shown;
    const shown = new Set(was.shown);
    const last = Math.min(model.turns.length, n + 6);
    for (let k = Math.max(1, n - 3); k <= last; k += 1) shown.add(k);
    return shown;
  };

  const place = {
    scroller,
    focusWords: () => scroller()?.focus({ preventScroll: true }),
    onScroll: (onMoved) => {
      cancelAnimationFrame(frame.current);
      frame.current = requestAnimationFrame(look);
      scrolledAt.current = performance.now();
      soon();
      const sc = scroller();
      if (aim.current && Math.abs(aim.current.top - sc.scrollTop) > 60) {
        onMoved?.();
      }
    },
    /** Goes to a turn; `at="reply"` to its reply, `open` opens that too. */
    go: (n, { at, open = at === "reply", focus } = {}) =>
      wait({ kind: "turn", n, at, focus }, (was) => ({
        ...was,
        shown: revealed(was, n),
        open: open ? new Set(was.open).add(n) : was.open,
      })),
    /** Goes to the words of a quote. The focus goes to its letter there, to
     * `focus`, or pressed with the `mouse` to the turn. */
    toWords: (v, { focus, mouse = false } = {}) => {
      const e = placeOf(model, v);
      if (!e?.msg) return;
      setTold(false);
      wait({ kind: "quote", v, focus, mouse }, (was) => ({
        ...was,
        shown: revealed(was, e.msg.x),
      }));
    },
    /** Goes from a letter in the words (`el`) back to the claim. */
    toClaim: (v, el, { mouse = false } = {}) => {
      const there = find(`.claim [data-v="${v}"]:not(.door)`)?.closest(
        "button",
      );
      const gone =
        !wide &&
        !isLow() &&
        (!there || topOf(there) < topOf(root.current) + BAR);
      if (gone && !told) {
        from.current = { el, top: scroller().scrollTop };
        setTold(true);
      }
      const back = mouse && !gone && !told ? el?.closest(".turn") : null;
      wait({ kind: "claim", v, inPlace: gone || told, back });
    },
    /** Goes to the first or the last turn in one step, where turns would come
     * in on the way there; false where the browser does it by itself. */
    toEnd: (way) => {
      if (!view.all || !find(".run")) return false;
      const sc = scroller();
      sc.scrollTop = way < 0 ? 0 : sc.scrollHeight;
      return true;
    },
    /** Changes what is shown without moving `anchor` under the eye. */
    keep: (anchor, change, more = {}) => {
      const el = find(anchor);
      wait(
        el ? { kind: "keep", anchor, top: topOf(el), ...more } : null,
        change,
      );
    },
    /** Closes the claim that was opened in place; `back` gives the letter one
     * came from and the place in the words. */
    untell: (back) => {
      if (!told) return false;
      setTold(false);
      const was = from.current;
      from.current = null;
      if (back) {
        if (was) scroller().scrollTop = was.top;
        const goal = was?.el?.isConnected ? was.el : find(".st");
        goal?.focus({ preventScroll: true });
      }
      return true;
    },
  };

  // Adds the next turns where a run of them comes near, beside the turn being
  // read: that one stands still, whichever side they come in. One batch a
  // frame, drawn at once, so no scroll falls between measuring and drawing.
  const fill = () => {
    const sc = scroller();
    if (!view.all || !sc?.clientHeight || settling.current || pending.current) {
      return;
    }
    const edge = (wide ? sc : root.current).getBoundingClientRect();
    const within = (el, far) =>
      bottomOf(el) > edge.top - far && topOf(el) < edge.bottom + far;
    const all = (selector) => [...root.current.querySelectorAll(selector)];
    const focused = document.activeElement;
    const N = model.turns.length;
    const runs = all(".run").filter((el) => within(el, AHEAD));
    // The ends stay, for the keys that go there, and the turn that broke, for
    // the button under it.
    const far = all(".turn")
      .filter((el) => !within(el, AWAY) && !el.contains(focused))
      .map((el) => Number(el.dataset.x))
      .filter((n) => n > 3 && n < N - 2 && n !== model.home);
    if (!runs.length && !far.length) return;
    // What changes above the words in sight moves the scroll by as much, and
    // that would stop one that is still on its way: it waits for the rest.
    const rests = performance.now() - scrolledAt.current > REST;
    const isAbove = (el) => Number(el.dataset.to) < now.current;
    const next =
      runs.find((el) => !isAbove(el)) ??
      runs.find((el) => rests || within(el, CLOSE));
    if (!next && !rests) {
      soon();
      return;
    }
    let come = [];
    if (next) {
      const from = Number(next.dataset.from);
      const to = Number(next.dataset.to);
      come = Array.from({ length: NEXT_TURNS }, (_, k) =>
        isAbove(next) ? to - k : from + k,
      ).filter((n) => n >= from && n <= to);
    }
    const isBelow = (n) => n > now.current;
    const many = far.length - far.filter(isBelow).length > MOST_FAR;
    const leave = rests || many ? far : far.filter(isBelow);
    flushSync(() =>
      place.keep(
        `#turn-${now.current}`,
        (was) => {
          const shown = new Set([...was.shown, ...come]);
          leave.forEach((n) => shown.delete(n));
          return { ...was, shown };
        },
        // Whoever stands on the line of the run goes on to the turn beside it.
        next?.contains(focused) ? { focus: `#turn-${come[0]}` } : {},
      ),
    );
  };
  filling.current = fill;
  return { reading, place };
}
