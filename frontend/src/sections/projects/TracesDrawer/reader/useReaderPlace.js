import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { flushSync } from "react-dom";
import { MANY, placeOf, turnName } from "./conversationModel";
import { tidy } from "./readerText";
import { WHO } from "./words";

// Where one is in the words: opening, going to a turn or to marked words,
// which turn is being read, and keeping the words still under the eye when
// something above them changes. All of it measures the page and writes to it
// before it is painted, so nothing is seen to jump.
//
// Opened at its beginning a conversation starts at the top. Opened at a turn
// something is said of, that stands still: in two columns "Broke here" always
// lands at the same height, about a third of the way down, and all else is
// laid around it. With J, J, J the words that broke change in place and the
// eye does not search. Above it stands the question, more of the reply before
// it, and earlier turns as far as they fit whole. No room is made above the
// first turn: one that broke there begins at the top like every other.

const LINE = 22;
const BUBBLE = 16;
const FOOT = 48;
const EARLIER_LINE = 18;
const EARLIER_TURN = 40;
const MOST_EARLIER = 12;
const FAR = 4000;
// A long conversation comes in as one scrolls: so many turns at a time, while
// they are still this far out of sight, above not before the scroll has come
// to rest or they are close. Turns far away leave again, for what a page
// costs to draw grows with everything that is in it.
const NEXT_TURNS = 4;
const AHEAD = 1400;
const CLOSE = 500;
const REST = 200;
const AWAY = 3000;
const MOST_FAR = 16;

const matches = (query) =>
  typeof window !== "undefined" && Boolean(window.matchMedia?.(query)?.matches);
/** A window this low (400 % zoom) scrolls as one page. */
export const isLow = () => matches("(max-height: 480px)");
const isCalm = () => matches("(prefers-reduced-motion: reduce)");

const topOf = (el) => el.getBoundingClientRect().top;
const bottomOf = (el) => el.getBoundingClientRect().bottom;

/** The height at which "Broke here" stands in a screen this high whose words
 * begin `under` its bars. */
export const stillAt = (height, under = 0) =>
  Math.round(Math.max(232, Math.min(294, height * 0.325))) - under;

/**
 * Where the words that broke land, from the top of the words, given how far
 * down their first quote ends (`need`): where that would fall below the lower
 * edge they move up until it is there, at most until they are the first line.
 */
export const spotOf = ({ still, room, need }) =>
  Math.max(BUBBLE, Math.min(still, room - FOOT - need));

/** Lights a quote and its letter wherever they stand. */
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

// Presses what folds these words away; false where nothing does.
function unfold(el) {
  const hidden = el.closest("[hidden]");
  const block = el.closest("[data-hide]");
  const button = block
    ? el
        .closest("[data-m]")
        ?.querySelector(`[data-fold="${block.dataset.hide}"]`)
    : hidden?.previousElementSibling;
  if (!hidden || !button?.matches("button")) return false;
  flushSync(() => button.click());
  return true;
}

/**
 * `root`: the screen's element. `turns`: those of the model (readConversation)
 * and `shown` the numbers of those in the page, which `setShown` changes.
 * `home`: the number of the turn it opened at, null for its beginning.
 * `over`: what is laid over the words. `openTurn(n)` opens a turn's reply and
 * shows its marks in full. `all`: the others come in as one scrolls; `stays`:
 * none of them leaves the page, as while one searches. `ready`: the words are
 * there. `kept` is where the conversation keeps its place while the screen is
 * open. `say` tells a screen reader where a jump ended. `onAway(id)` is asked
 * for the words of a quote whose turn is not loaded, `onTell` to open the
 * claim over the words in one column.
 */
export default function useReaderPlace({
  root,
  wide,
  turns,
  shown,
  setShown,
  home = null,
  over = null,
  openTurn,
  all = true,
  stays = false,
  ready = true,
  kept,
  say,
  onAway,
  onTell,
}) {
  const [reading, setReading] = useState(
    () => kept.reading ?? (home ?? turns[0]?.n ?? 1) - 1,
  );
  // How many lines the question above the break may have (UserWords).
  const [rows, setRows] = useState(null);
  const now = useRef(reading);
  // The turn a jump went to, and the place it ended at: it stays lit until one
  // scrolls on. `first`: nobody has scrolled since the opening.
  const aim = useRef(null);
  const frame = useRef(0);
  const filled = useRef(0);
  const scrolledAt = useRef(-Infinity);
  const given = useRef(0);

  const find = (selector) => root.current?.querySelector(selector) ?? null;
  const box = (n) => find(`#turn-${n}`);
  const scroller = useCallback(() => {
    if (isLow()) return root.current;
    return root.current?.querySelector(wide ? ".talk" : ".sheet") ?? null;
  }, [root, wide]);
  const still = () => {
    const talk = find(".talk");
    if (!talk) return 0;
    return stillAt(
      root.current.clientHeight,
      topOf(talk) - topOf(root.current),
    );
  };
  // What has to stand still: the line above the reply something is said of,
  // else that reply.
  const stand = () => {
    if (!wide || isLow() || home === null) return null;
    const turn = box(home);
    return (
      turn?.querySelector(".here") ?? turn?.querySelector(".reply") ?? null
    );
  };

  const upper = () => {
    const sc = scroller();
    return sc ? topOf(sc) : 0;
  };
  // The bars that stand over the words in one column.
  const headroom = () => {
    if (isLow()) return 12;
    if (wide) return 14;
    const bars = [...root.current.querySelectorAll(".stuck[data-on], .rail")];
    return bars.reduce((sum, el) => sum + el.offsetHeight, 0) + 12;
  };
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
    // Turns that come in on the way would move the place it goes to.
    const grows = all && find(".run");
    const near = Math.abs(top - sc.scrollTop) < FAR;
    const behavior = jump || grows || !near || isCalm() ? "auto" : "smooth";
    if (sc.scrollTo) sc.scrollTo({ top, behavior });
    else sc.scrollTop = top;
    return top;
  };

  const read = (index) => {
    kept.reading = index;
    if (index === now.current) return;
    now.current = index;
    setReading(index);
  };

  // Which turn is being read: the one at the height where "Broke here" stands,
  // as far as there is anything above it, else a little under the upper edge.
  const look = () => {
    const sc = scroller();
    if (!sc) return;
    kept.top = sc.scrollTop;
    if (wide) sc.toggleAttribute("data-under", sc.scrollTop > 2);
    const claim = find(".claimed");
    const stuck = find(".stuck");
    if (!wide && !isLow() && claim && stuck) {
      const gone = bottomOf(claim) <= upper() + stuck.offsetHeight + 1;
      stuck.toggleAttribute("data-on", gone);
    }
    const there = [...root.current.querySelectorAll(".turn")];
    if (!there.length || !sc.clientHeight) return;
    const eye = home === null ? 40 : Math.min(sc.scrollTop, still() - 40);
    const line = wide
      ? upper() + (isLow() ? 56 : 40 + eye)
      : bottomOf(find(".rail") ?? sc) + 56;
    const end = sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 4;
    let at = there.find((el) => bottomOf(el) > line) ?? there.at(-1);
    if (end && sc.scrollTop > 60) at = there.at(-1);
    let index = Number(at.dataset.x) - 1;
    if (aim.current && Math.abs(aim.current.top - sc.scrollTop) < 4) {
      index = aim.current.index;
    }
    read(index);
  };

  // ---- Opening ----

  const roomFor = (here, n) => {
    const turn = box(n);
    const ask = turn?.querySelector(".ask");
    if (!ask || topOf(here) < topOf(ask)) return null;
    const besides = topOf(here) - topOf(turn) - ask.offsetHeight;
    const free = still() - BUBBLE - besides - BUBBLE;
    return Math.max(3, Math.min(8, Math.floor(free / LINE)));
  };

  // Lays everything around the line at which "Broke here" stands.
  const settle = () => {
    const sc = scroller();
    const col = find(".talk > .col");
    if (!sc || !col) return;
    col.style.paddingTop = "";
    col.style.minHeight = "";
    col.style.setProperty("--lead", 1);
    sc.scrollTop = 0;
    given.current = 0;
    let top = 0;
    if (stand() && sc.clientHeight) {
      const lines = roomFor(stand(), home);
      if (lines) {
        flushSync(() =>
          setRows(new Map([[home - 1, { rows: lines, slack: 50 }]])),
        );
      }
      const y = (edge) => edge - upper() + sc.scrollTop;
      const quote = stand().parentElement.querySelector(".q:not(.door)");
      const spot = spotOf({
        still: still(),
        room: sc.clientHeight,
        need: quote ? Math.max(0, bottomOf(quote) - topOf(stand())) : 72,
      });
      given.current = still() - spot;
      const free = () => spot - y(topOf(stand()));
      if (find(".folded.prior") && free() >= EARLIER_LINE) {
        const more = Math.floor(free() / EARLIER_LINE);
        col.style.setProperty("--lead", Math.min(4, 1 + more));
      }
      const first = () => Number(find(".turn")?.dataset.x ?? 1);
      for (let k = 0; k < MOST_EARLIER; k += 1) {
        const n = first() - 1;
        if (free() < EARLIER_TURN || !turns.some((turn) => turn.n === n)) break;
        flushSync(() => setShown((was) => new Set(was).add(n)));
        if (free() < 0) {
          flushSync(() =>
            setShown((was) => new Set([...was].filter((one) => one !== n))),
          );
          break;
        }
      }
      const left = Math.round(free());
      const begins = first() === (turns[0]?.n ?? 1);
      if (left > 0 && !begins) {
        const padding = parseFloat(getComputedStyle(col).paddingTop) || 0;
        col.style.paddingTop = `${padding + left}px`;
      }
      top = Math.max(0, -left);
      if (begins && top < FOOT) top = 0;
      // Also where nothing is scrolled yet but more turns come in above.
      if (top || !begins) col.style.minHeight = `${top + sc.clientHeight}px`;
      sc.scrollTop = top;
    }
    aim.current = { index: (home ?? turns[0]?.n ?? 1) - 1, top, first: true };
    look();
  };

  // The newest of both, for what runs later.
  const settling = useRef(settle);
  settling.current = settle;
  const looking = useRef(look);
  looking.current = look;
  const opened = useRef(false);
  useLayoutEffect(() => {
    if (!ready || opened.current) return;
    opened.current = true;
    const was = kept.top;
    // The microtask runs once the turns have cut their long messages and the
    // screen's element is known, and before the page is painted.
    queueMicrotask(() => {
      const sc = scroller();
      if (!sc) return;
      if (was === undefined) {
        settling.current();
        return;
      }
      // Coming back to a conversation finds the same place.
      sc.scrollTop = was;
      aim.current = { index: now.current, top: sc.scrollTop };
      looking.current();
    });
    // Only when the conversation is opened.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready]);

  // The screen changed its size, or its letters arrived: what stands still is
  // put in its place again, but only while nobody has scrolled.
  const again = useRef(null);
  again.current = () => {
    const sc = scroller();
    if (!aim.current?.first || !sc) return;
    if (Math.abs(aim.current.top - sc.scrollTop) <= 4) settle();
  };
  // After the layout: only then is the screen's element known in what is drawn
  // inside of it.
  useEffect(() => {
    let live = true;
    document.fonts?.ready?.then(() => live && again.current());
    if (typeof ResizeObserver === "undefined") return () => (live = false);
    let size = null;
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect;
      const next = `${Math.round(width)}x${Math.round(height)}`;
      if (size && size !== next) again.current();
      size = next;
    });
    observer.observe(root.current);
    return () => {
      live = false;
      observer.disconnect();
    };
  }, [root]);

  // ---- Moving ----

  const reveal = (n) =>
    setShown((was) => {
      if (was.has(n)) return was;
      const next = new Set(was);
      turns
        .filter((turn) => turn.n >= n - 3 && turn.n <= n + 6)
        .forEach((turn) => next.add(turn.n));
      return next;
    });

  // Changes what is in the page while `el`, or the turn one reads, stays where
  // it is.
  const keep = (change, selector = `#turn-${now.current + 1}`) => {
    const sc = scroller();
    const before = sc && find(selector);
    const from = sc?.scrollTop;
    const top = before && topOf(before);
    flushSync(change);
    const after = find(selector);
    if (after && before) {
      // How far it moved within the words. Browsers follow it with the scroll
      // by themselves, as far as the words reach at that moment, so what one
      // sees of the way is not all of it.
      const moved = topOf(after) + sc.scrollTop - (top + from);
      if (Math.abs(moved) > 0.5) {
        // The room that lets the last turn stand still ends where it did.
        const col = find(".talk > .col");
        const least = parseFloat(col?.style.minHeight);
        if (least) col.style.minHeight = `${least + moved}px`;
      }
      const goal = from + moved;
      if (Math.abs(sc.scrollTop - goal) > 0.5) sc.scrollTop = goal;
      if (aim.current)
        aim.current = { ...aim.current, top: aim.current.top + moved };
    }
    look();
  };

  /** Goes to a turn, `at="reply"` to its reply, which is opened then. `stay`:
   * pressed with a key, the focus stays where it is. */
  const go = (index, at, { stay = false } = {}) => {
    const n = index + 1;
    const broke = over?.turns.get(index)?.here;
    flushSync(() => {
      reveal(n);
      if (at === "reply" || broke) openTurn(n);
    });
    const turn = box(n);
    if (!turn) return false;
    const line = turn.querySelector(".here");
    const reply = line ?? turn.querySelector(".reply");
    const el = at === "reply" && reply ? reply : turn;
    const held = n === home ? stand() : null;
    let top;
    if (held) {
      top = bring(held, { below: still() - headroom() - given.current });
    } else if (line && wide && !isLow()) {
      top = bring(line, { below: still() - headroom() });
    } else top = bring(el);
    aim.current = { index, top };
    read(index);
    flash(el);
    const name = turnName(
      turns.find((one) => one.n === n),
      turns.at(-1).n,
      over?.turns.get(index),
    );
    // A turn that takes the focus says its own name.
    if (stay) say(name);
    else turn.focus({ preventScroll: true });
    return true;
  };

  /** Goes to the words that carry this letter. The focus goes to the letter
   * there, pressed with the `mouse` to the turn; `stay` leaves it. */
  const toWords = (id, { mouse = false, stay = false } = {}) => {
    const place = placeOf(over, id);
    if (!place) {
      onAway?.(id);
      return;
    }
    const n = place.index + 1;
    flushSync(() => {
      reveal(n);
      openTurn(n);
    });
    const turn = box(n);
    const words = () =>
      turn.querySelector(`.q[data-v="${id}"]:not(.around .q, .line .q)`) ??
      turn.querySelector(`.q[data-v="${id}"]`);
    // Its words may be in a part that is folded, inside another one.
    for (let k = 0; k < 3 && words() && unfold(words()); k += 1);
    const el = words();
    if (!el) {
      go(place.index, "reply", { stay });
      return;
    }
    const view = (wide ? scroller() : root.current).getBoundingClientRect();
    const out =
      topOf(el) < view.top + headroom() || bottomOf(el) > view.bottom - FOOT;
    if (out) {
      // The turn stands at the top when its words are then on the screen, else
      // the words themselves do.
      const fits =
        bottomOf(el) - topOf(turn) <= view.height - headroom() - FOOT;
      const top = fits ? bring(turn) : bring(el, { below: 72 });
      aim.current = { index: place.index, top };
    }
    // A name of the sentence has no letter: its turn takes the focus.
    const letter = turn.querySelector(`.fn[data-v="${id}"]`);
    if (!stay) (mouse ? turn : letter ?? turn).focus({ preventScroll: true });
    // In a wide table or a long line of code the words may stand to the right
    // of what is in sight.
    const end = letter ?? el;
    const side = end.closest(".md-scroll, pre, .mono");
    if (side) {
      const s = side.getBoundingClientRect();
      const l = end.getBoundingClientRect();
      if (l.right > s.right - 8 || l.left < s.left) {
        side.scrollLeft += l.left - s.left - s.width / 2;
      }
    }
    light(root.current, id);
    root.current
      .querySelectorAll(`.q[data-v="${id}"]`)
      .forEach((one) => flash(one));
    const quote = over.quotes.find((v) => v.n === id);
    const said = quote ? `, ${WHO[quote.at.role]}: ${tidy(quote.text)}` : "";
    say(`Turn ${n}${said}`);
  };

  /** Goes from a letter in the words (`el`) back to where it is explained. In
   * one column that may have scrolled away: then it opens over the words, and
   * the words one came from stand just under it. */
  const from = useRef(null);
  const toClaim = (id, el, { mouse = false } = {}) => {
    const there = () => find(`.claimed [data-v="${id}"]:not(.door)`);
    const claim = there()?.closest("button");
    const gone = !wide && !isLow() && (!claim || topOf(claim) < upper() + 36);
    if (gone && onTell) {
      from.current = { el, top: scroller().scrollTop };
      flushSync(() => onTell(true));
      const told = find(`.told [data-v="${id}"]:not(.door)`)?.closest("button");
      const under = bottomOf(find(".told") ?? el) + 12 - (topOf(el) - LINE);
      if (under > 0) scroller().scrollTop -= under;
      flash(told);
      told?.focus({ preventScroll: true });
    } else if (claim) {
      flash(claim);
      const back = mouse ? el?.closest(".turn") : null;
      (back ?? claim).focus({ preventScroll: true });
      if (wide) claim.scrollIntoView?.({ block: "nearest" });
    }
    light(root.current, id);
  };
  /** Back to the letter one came from, once the claim over the words is
   * closed. */
  const comeBack = () => {
    const was = from.current;
    from.current = null;
    if (was) scroller().scrollTop = was.top;
    const goal = was?.el?.isConnected ? was.el : find(".st");
    goal?.focus({ preventScroll: true });
  };

  // ---- Turns that come and go as one scrolls ----

  const soon = () => {
    if (!all) return;
    cancelAnimationFrame(filled.current);
    filled.current = requestAnimationFrame(() => fill.current());
  };
  // Adds the next turns where a run of them comes near, beside the turn being
  // read: that one stands still, whichever side they come in. One batch a
  // frame, drawn at once, so no scroll falls between measuring and drawing.
  const fill = useRef(null);
  fill.current = () => {
    const sc = scroller();
    if (!all || !sc?.clientHeight) return;
    const edge = (wide ? sc : root.current).getBoundingClientRect();
    const within = (el, far) =>
      bottomOf(el) > edge.top - far && topOf(el) < edge.bottom + far;
    const every = (selector) => [...root.current.querySelectorAll(selector)];
    const focused = document.activeElement;
    const last = turns.at(-1)?.n ?? 0;
    const isAbove = (el) => Number(el.dataset.to) < now.current + 1;
    // In one column the claim stands over the words: turns that came in between
    // the two would push it away before anybody has read it.
    const untouched =
      aim.current?.first && Math.abs(aim.current.top - sc.scrollTop) <= 4;
    const runs = every(".run").filter(
      (el) => within(el, AHEAD) && (wide || !untouched || !isAbove(el)),
    );
    // The ends stay, for the keys that go there, and what stands still.
    const far =
      stays || turns.length <= MANY
        ? []
        : every(".turn")
            .filter((el) => !within(el, AWAY) && !el.contains(focused))
            .map((el) => Number(el.dataset.x))
            .filter((n) => n > 3 && n < last - 2 && n !== home);
    if (!runs.length && !far.length) return;
    // What changes above the words in sight moves the scroll by as much, and
    // that would stop one that is still on its way: it waits for the rest.
    const rests = performance.now() - scrolledAt.current > REST;
    const next =
      runs.find((el) => !isAbove(el)) ??
      runs.find((el) => rests || within(el, CLOSE));
    if (!next && !rests) {
      soon();
      return;
    }
    let come = [];
    if (next) {
      const a = Number(next.dataset.from);
      const b = Number(next.dataset.to);
      come = Array.from({ length: NEXT_TURNS }, (_, k) =>
        isAbove(next) ? b - k : a + k,
      ).filter((n) => n >= a && n <= b);
    }
    const isBelow = (n) => n > now.current + 1;
    const many = far.length - far.filter(isBelow).length > MOST_FAR;
    const leave = rests || many ? far : far.filter(isBelow);
    const held = next?.contains(focused);
    keep(() =>
      setShown((was) => {
        const now1 = new Set([...was, ...come]);
        leave.forEach((n) => now1.delete(n));
        return now1;
      }),
    );
    // Whoever stands on the line of the run goes on to the turn beside it.
    if (held) box(come[0])?.focus({ preventScroll: true });
    soon();
  };
  useLayoutEffect(
    () => () => {
      cancelAnimationFrame(filled.current);
      cancelAnimationFrame(frame.current);
    },
    [],
  );
  useLayoutEffect(() => {
    if (ready) soon();
    // When the turns that are there change, others may have to come.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready, turns, shown.size]);

  const onScroll = () => {
    cancelAnimationFrame(frame.current);
    frame.current = requestAnimationFrame(() => looking.current());
    scrolledAt.current = performance.now();
    soon();
  };
  const scrolled = useRef(onScroll);
  scrolled.current = onScroll;
  useEffect(() => {
    const el = root.current;
    const listener = (event) => {
      if (event.target === scroller()) scrolled.current();
    };
    el.addEventListener("scroll", listener, { capture: true, passive: true });
    return () => el.removeEventListener("scroll", listener, { capture: true });
  }, [root, scroller]);

  /** Goes to the first or the last turn in one step, where turns would come in
   * on the way there; false where the browser does it by itself. */
  const toEnd = (way) => {
    if (!all || !find(".run")) return false;
    const last =
      way < 0 ? turns.slice(0, NEXT_TURNS) : turns.slice(-NEXT_TURNS);
    flushSync(() =>
      setShown((was) => new Set([...was, ...last.map((turn) => turn.n)])),
    );
    const sc = scroller();
    sc.scrollTop = way < 0 ? 0 : sc.scrollHeight;
    return true;
  };

  return {
    reading,
    rows,
    scroller,
    focusWords: () => scroller()?.focus({ preventScroll: true }),
    go,
    keep,
    toWords,
    toClaim,
    comeBack,
    toEnd,
    /** The turns that are in sight, by their place. */
    inSight: () => {
      const view = (scroller() ?? root.current).getBoundingClientRect();
      return [...root.current.querySelectorAll(".turn")]
        .filter((el) => bottomOf(el) > view.top && topOf(el) < view.bottom)
        .map((el) => Number(el.dataset.x) - 1);
    },
  };
}
