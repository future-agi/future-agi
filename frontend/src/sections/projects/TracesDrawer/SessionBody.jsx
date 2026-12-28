import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { flushSync } from "react-dom";
import PropTypes from "prop-types";
import { Button, Tooltip } from "@mui/material";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import Iconify from "src/components/iconify";
import { firstTurns, readConversation } from "./reader/conversationModel";
import { ReaderContext } from "./reader/readerContext";
import { Press } from "./reader/ReaderParts";
import TurnList, { TurnRail } from "./reader/TurnList";
import useReaderPlace from "./reader/useReaderPlace";
import ReadingPlace, { useLaid, useWelcome } from "./ReadingPlace";
import { GivenAnswers } from "./SessionAnnotations";
import { SessionDetails } from "./SessionBar";
import SessionConversation from "./SessionConversation";
import SessionEvalsList from "./SessionEvalsList";
import SessionHead from "./SessionHead";
import SessionTimeline from "./SessionTimeline";
import { useScreenChoices } from "./screenChoices";
import selectedWords from "./selectedWords";
import { count, factsLine } from "./screenWords";
import { callsOf, MAX_LOADED_TRACES } from "./sessionView";
import useFind from "./useFind";
import { breakOf, brokeTraceOf, knowsBreak, langOf } from "./useSessionReading";
import WordsGone from "./WordsGone";

// One open conversation: the left column with its turns, and the words with
// what stands over them. It is made anew for every session; what was open in
// one, and where one was, is kept in `held` for as long as the screen is open.

// With so many turns or fewer all of them stand in the page from the start.
const ALL_AT_ONCE = 28;
const PAGE = 10;
// A match lands this far down the words.
const MATCH_AT = 0.38;
// Opened from its topic the words wait at most this long for where it broke.
const PATIENT_MS = 1500;
// Scrolled no further than this one is still at the beginning.
const AT_TOP = 8;
const NONE = new Set();

const toggled = (set, one, on) => {
  if (set.has(one) === on) return set;
  const next = new Set(set);
  if (on) next.add(one);
  else next.delete(one);
  return next;
};
// Whether the reply of a turn nobody touched is open: opened at a turn (its
// number is `home`) only that one is, else every one.
const isOpenAtFirst = (view, home, index) =>
  view.all ?? (home === null || index + 1 === home);
// Whether a reply is more than one glance: only such ones are worth a fold.
const isLong = (turn) =>
  turn.messages.some(
    ({ role, text }) =>
      role === "agent" &&
      (text.length > 200 || text.trim().split("\n").length > 3),
  );

/**
 * Where the turn is that the screen was asked to open at, by its trace
 * (`at.traceId`), or in links from before that by its number (`at.turn`).
 * `{index, seeking}`: `seeking` while it may still come in with a page.
 */
function useOpening(at, words) {
  const { exchanges, status, total, full, pageFailed, loadingMore } = words;
  const asked = at?.traceId || at?.turn ? at : null;
  const [over, setOver] = useState(false);
  const tried = useRef(false);
  const index = useMemo(() => {
    if (!asked) return null;
    const turn = asked.traceId
      ? exchanges.find(({ traceId }) => traceId === asked.traceId)
      : exchanges.find((one) => one.index === asked.turn - 1);
    return turn?.index ?? null;
  }, [asked, exchanges]);
  const last = (exchanges.at(-1)?.index ?? -1) + 1;
  const more = total !== null && last < total && !full && !pageFailed;
  const seeking =
    Boolean(asked) && status === "ready" && index === null && !over && more;
  useEffect(() => {
    if (!seeking || loadingMore) return;
    // The number names the page it is on, without the ones before it. A trace
    // alone is looked for page by page.
    if (asked.turn > last && !tried.current) {
      tried.current = true;
      words.loadAt(asked.turn - 1).catch(() => setOver(true));
    } else if (tried.current) setOver(true);
    else words.loadNext();
    // `words` is another object in every drawing; what is asked depends on how
    // many turns are here.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seeking, loadingMore, last, asked]);
  return { index, seeking };
}

const Grey = () => (
  <div className="greylines" aria-hidden="true">
    {["78%", "52%", "88%", "40%", "70%"].map((width) => (
      <div key={width}>
        <i className="sk" style={{ width }} />
      </div>
    ))}
  </div>
);

/** What one can do with the conversation, at the foot of the column. */
function Ways({ actions, disabled }) {
  return (
    <div className="ways">
      <div className="actions">
        {actions.map((action) => (
          <Tooltip key={action.id} title={action.tip ?? ""} arrow>
            <span>
              <Button
                variant="outlined"
                color="inherit"
                size="medium"
                data-action={action.id}
                disabled={disabled || action.busy}
                onClick={action.onClick}
              >
                {action.text}
                {action.count > 0 && (
                  <span className="nn" style={{ marginLeft: 6 }}>
                    {action.count}
                  </span>
                )}
              </Button>
            </span>
          </Tooltip>
        ))}
      </div>
    </div>
  );
}
Ways.propTypes = {
  actions: PropTypes.array.isRequired,
  disabled: PropTypes.bool,
};

/** How far the search reaches, only while it does not reach everything. `none`:
 * what was typed was found nowhere. */
function Reach({ words, typed, none }) {
  const { exchanges, total, full, loadingAll, loadAll } = words;
  const part = total !== null && exchanges.length < total;
  // The calls of a run or a call came with its words, and are searched once
  // they are open; those of a session never are, open or not.
  const closed = exchanges.some(({ toolCount, messages }) =>
    none
      ? toolCount === null || toolCount > 0
      : typed && toolCount > 0 && !messages.some((message) => message.tool),
  );
  if (!part && !closed) return null;
  return (
    <div className="reach">
      {part && (
        <span data-testid="session-search-scope-notice">
          {`Searched ${exchanges.length} of ${count(total, "turn")}.`}
        </span>
      )}
      {part && !full && (
        <Press
          className="ref"
          data-testid="session-load-all"
          disabled={loadingAll}
          onClick={loadAll}
        >
          {loadingAll
            ? "Loading..."
            : `Load all ${Math.min(MAX_LOADED_TRACES, total)}`}
        </Press>
      )}
      {closed && <span>Tool calls are not searched.</span>}
    </div>
  );
}
Reach.propTypes = {
  words: PropTypes.object.isRequired,
  typed: PropTypes.bool,
  none: PropTypes.bool,
};

const SessionBody = React.forwardRef(function SessionBody(
  {
    root,
    words,
    unit = "session",
    sessionId,
    projectId,
    wide,
    held,
    at = null,
    tab,
    onTab,
    raw,
    onRaw,
    finding,
    onFinding,
    query,
    onQuery,
    form = null,
    session,
    fromTopic = false,
    awaitsReading = false,
    drawn = false,
    labels,
    can = false,
    judges,
    removal = null,
    onOpenTrace,
    given,
    facts,
    details,
    actions,
    evalCount,
    evalsUnread = false,
    onEvalsNear,
    newTask,
    timeline = false,
    onTrace,
    onCopyTurn,
    say,
  },
  ref,
) {
  const { status, exchanges, total, loaded } = words;
  const ready = status === "ready";

  // ---- The reading over the words ----
  // What it says of them is there with them, or it comes later and moves none
  // of them. While somebody answers labels it is hidden until asked for.
  const column = useRef(null);
  const wordsDrawn = useRef(false);
  const isJudged = Boolean(judges) && judges.current === sessionId;
  const placeRef = useRef(null);
  const hold = useCallback((change) => {
    if (placeRef.current) placeRef.current.keep(change);
    else change();
  }, []);
  const reading1 = useWelcome({
    id: sessionId,
    reading: session.reading,
    column: wide ? column : null,
    // Whoever came for it waits for nothing.
    late: !fromTopic && wordsDrawn.current && !isJudged,
    keep: wide ? null : hold,
  });
  const laid = useLaid({
    id: sessionId,
    drawn: wordsDrawn.current,
    inSight: () => placeRef.current?.inSight() ?? [],
    keep: hold,
  });
  const { meet, lay } = laid;
  const whole = reading1 ? laid.over : null;
  const [asksReading, setAsksReading] = useState(false);
  const isQuiet = Boolean(form) && !asksReading;
  const over = isQuiet ? null : whole;
  const soft = isQuiet ? null : laid.soft;
  // One that goes for a moment, as from the column into the form, leaves what
  // it laid where it is.
  const onOver = useCallback(
    (next, partial) => {
      if (next) lay(next, partial);
    },
    [lay],
  );

  // ---- Where it opens ----
  // At the turn a link names, from a topic at the one that broke, else, and
  // always with the label form, at its beginning. Where it opened stays,
  // whatever is laid over the words later. What draws the reading may be a
  // moment behind the words; they do not wait for it for long.
  const [patient, setPatient] = useState(true);
  useEffect(() => {
    if (!ready) return undefined;
    const timer = setTimeout(() => setPatient(false), PATIENT_MS);
    return () => clearTimeout(timer);
  }, [ready]);
  const link = at?.traceId || at?.turn ? at : null;
  const isOpened = held.home !== undefined;
  const toBreak = fromTopic && !link && !form && !isOpened;
  const waits =
    fromTopic &&
    !form &&
    !isOpened &&
    ready &&
    exchanges.length > 0 &&
    patient &&
    !knowsBreak({ exchanges, over: whole, waiting: session.waiting }) &&
    Boolean(session.reading || session.waiting);
  // The turn that broke may stand on a page that is not here yet.
  const far = useMemo(() => {
    if (!toBreak || waits || !ready) return null;
    const traceId = brokeTraceOf(session.reading);
    if (!traceId || exchanges.some((one) => one.traceId === traceId)) {
      return null;
    }
    return { traceId, turn: session.reading.diagnosis.broke_turn };
  }, [toBreak, waits, ready, session.reading, exchanges]);
  const opening = useOpening(link ?? far, words);
  const settled = ready && !opening.seeking && !waits;
  if (settled && !isOpened) {
    let index = null;
    // A link to its first turn opens it at its beginning.
    if (link) index = opening.index || null;
    else if (toBreak) {
      index = breakOf({ exchanges, reading: session.reading, over: whole });
    }
    held.home = index === null ? null : index + 1;
  }
  const home = held.home ?? null;
  const waiting = status === "waiting" || (ready && !settled);
  // Only words that are on the screen can be moved by what is laid over them.
  useEffect(() => {
    wordsDrawn.current = settled;
  });

  const was = useRef(null);
  const model = useMemo(() => {
    was.current = readConversation(exchanges, { total, was: was.current });
    return was.current;
  }, [exchanges, total]);
  const { turns, of } = model;
  // What the turns get of it stays the same object while pages come in, for
  // else each page would draw every reply again. A turn something changed for
  // is told so by itself (`made` in SessionConversation).
  const latest = useRef(model);
  latest.current = model;
  const steady = useMemo(
    () => ({
      at: (index) => latest.current.at(index),
      codes: () => latest.current.codes(),
      get turns() {
        return latest.current.turns;
      },
      get agents() {
        return latest.current.agents;
      },
      of,
    }),
    [of],
  );

  // ---- What is open ----
  // Opened at its beginning a session is there to be read: every reply is
  // open. Opened at a turn that one is, and the others are one line each.
  // `all` says how the replies are that nobody touched, `but` the others.
  const [view, setView] = useState(
    () => held.view ?? { all: null, but: NONE, calls: NONE },
  );
  useEffect(() => {
    held.view = view;
  }, [held, view]);

  // ---- Which turns are in the page ----
  const [shown, setShown] = useState(() => held.shown ?? NONE);
  const inPage = useMemo(() => {
    if (home === null && turns.length <= ALL_AT_ONCE) {
      return new Set(turns.map(({ n }) => n));
    }
    return shown.size ? shown : new Set(firstTurns(turns, home, wide));
  }, [turns, shown, home, wide]);
  useEffect(() => {
    held.shown = shown;
  }, [held, shown]);
  // A page that comes in while one reads near its beginning is in the page at
  // once; many at a time come in as one scrolls.
  const known = useRef(NONE);
  useLayoutEffect(() => {
    if (!settled) return;
    const before = known.current;
    known.current = new Set(turns.map(({ n }) => n));
    if (!before.size) {
      setShown((now) => (now.size ? now : inPage));
      return;
    }
    const fresh = turns.map(({ n }) => n).filter((n) => !before.has(n));
    if (!fresh.length || fresh.length > PAGE) return;
    setShown((now) => new Set([...now, ...fresh]));
    // Only when the turns that are loaded change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [turns, settled]);

  // ---- Where one is ----
  const openTurn = (n) => {
    setView((now) => ({
      ...now,
      but: toggled(now.but, n - 1, !isOpenAtFirst(now, home, n - 1)),
    }));
    // Whoever goes to a turn sees all that is said of it.
    meet(n - 1);
  };
  // In one column the claim opens over the words (`told`). "Another turn":
  // where it broke is chosen in the list (`choosing`).
  const [told, setTold] = useState(false);
  const [choosing, setChoosing] = useState(false);
  const choose = useRef(null);
  const registerChoice = useCallback((take) => {
    choose.current = take;
  }, []);
  const onChoosing = (on) => {
    if (!on || wide) {
      setChoosing(on);
      return;
    }
    // The open claim lies over the row of turns: it closes, and the row asks.
    flushSync(() => {
      setChoosing(true);
      setTold(false);
      if (tab !== "words") onTab("words");
    });
    root.current
      ?.querySelector(".rail ol [tabindex='0']")
      ?.focus({ preventScroll: true });
  };
  const place = useReaderPlace({
    root,
    wide,
    turns,
    shown: inPage,
    setShown,
    home,
    over,
    openTurn,
    stays: finding,
    ready: !waiting && turns.length > 0 && tab === "words",
    kept: held.place,
    say,
    onTell: setTold,
  });
  placeRef.current = place;

  // In one column the claim's line may stand beside the tabs for as long as
  // they are in sight (screenStyles).
  const { scroller } = place;
  useEffect(() => {
    const el = root.current;
    if (wide || !el) return undefined;
    const look = () =>
      column.current?.toggleAttribute(
        "data-top",
        (scroller()?.scrollTop ?? 0) <= AT_TOP,
      );
    look();
    const how = { capture: true, passive: true };
    el.addEventListener("scroll", look, how);
    return () => el.removeEventListener("scroll", look, how);
  }, [root, wide, scroller]);

  // Whoever judges one after the other (`judges`) has the focus on the buttons
  // of this one's reading once they are there: its row may say what broke
  // before one can answer it. Where there is nothing to answer it goes to what
  // the reading has, or without one to the words. It is taken from nobody who
  // went elsewhere meanwhile.
  useEffect(() => {
    const box = root.current;
    if (!isJudged || !box) return;
    const holder = document.activeElement;
    if (holder !== box && holder !== document.body) {
      judges.current = null;
      return;
    }
    const answer = box.querySelector(".claimed [aria-keyshortcuts='R']");
    const isComing =
      waiting ||
      (ready && !drawn) ||
      session.waiting ||
      Boolean(session.reading && !reading1);
    if (!answer && isComing) return;
    judges.current = null;
    const button =
      answer ?? box.querySelector(".claimed button, .stuck[data-on] button");
    if (button) button.focus({ preventScroll: true });
    else place.focusWords();
  });

  // What the tools gave back in the turn that broke is a part of what is
  // looked through. It is asked for only for a reading, and only where tools
  // were called; opened at that turn it stands there open, and the line above
  // the reply that broke keeps its place.
  const broken = exchanges.find((one) => one.index === whole?.broke?.index);
  const brokenId =
    broken?.toolCount > 0 && !broken.messages.some((message) => message.tool)
      ? broken.traceId
      : null;
  const { data: brokenTrace } = useGetTraceDetail(drawn ? brokenId : null, {
    projectId,
  });
  const calls = useMemo(
    () =>
      brokenId && brokenTrace
        ? new Map([[brokenId, callsOf(brokenTrace)]])
        : null,
    [brokenId, brokenTrace],
  );
  const opensCalls =
    calls !== null && fromTopic && home !== null && broken?.index === home - 1;
  useEffect(() => {
    if (!opensCalls) return;
    queueMicrotask(() =>
      placeRef.current?.keep(
        () =>
          setView((now) => ({
            ...now,
            calls: toggled(now.calls, home - 1, true),
          })),
        `#turn-${home} .reply`,
      ),
    );
  }, [opensCalls, home]);

  // ---- The search ----
  const [current, setCurrent] = useState(null);
  // The turn of the match one went to, and where that left the words: it is
  // the turn one reads until the words are scrolled on.
  const [matched, setMatched] = useState(null);
  const found = useFind(exchanges, finding ? query : "", {
    raw,
    current,
    callsOpen: view.calls,
  });
  const searching = finding && query.trim() !== "";
  const isAtMatch =
    searching &&
    matched !== null &&
    Math.abs((place.scroller()?.scrollTop ?? 0) - matched.top) < 4;
  const reading = isAtMatch ? matched.index : place.reading;
  const newest = useRef(null);
  newest.current = {
    place,
    found,
    current,
    query,
    home,
    reading,
    exchanges,
    onTrace,
    onCopyTurn,
    tab,
    onTab,
  };
  const applyQuery = (text) =>
    place.keep(() => {
      onQuery(text);
      setCurrent(null);
      setMatched(null);
    });
  const stepMatch = (way, text) => {
    const from = text === query ? current : null;
    if (text !== query) applyQuery(text);
    const now = newest.current.found;
    if (now.id !== null) {
      newest.current.place.go(now.id, undefined, { stay: true });
      return;
    }
    if (!now.total) return;
    const first = way > 0 ? 0 : now.total - 1;
    const next =
      from === null || from >= now.total
        ? first
        : (from + way + now.total) % now.total;
    let seen = 0;
    const [index] = [...now.turns].find(([, n]) => {
      seen += n;
      return next < seen;
    });
    flushSync(() => setCurrent(next));
    const mark = () =>
      root.current.querySelector(`[data-match-index="${next}"]`);
    // Words that stand only in the source, as a typed star does, have no mark:
    // their turn is the way to them.
    if (!mark()) newest.current.place.go(index, undefined, { stay: true });
    const el = mark();
    const box = place.scroller();
    if (!el || !box) return;
    el.closest("[hidden]")?.dispatchEvent(new Event("beforematch"));
    el.scrollIntoView?.({ block: "nearest", inline: "nearest" });
    const down =
      el.getBoundingClientRect().top - box.getBoundingClientRect().top;
    box.scrollTop += down - box.clientHeight * MATCH_AT;
    setMatched({ index, top: box.scrollTop });
  };

  // ---- What a turn can do: the same object for its whole life ----
  const on = useMemo(
    () => ({
      open: (index, next) => {
        newest.current.place.keep(
          () =>
            setView((now) => ({
              ...now,
              but: toggled(
                now.but,
                index,
                next !== isOpenAtFirst(now, newest.current.home, index),
              ),
            })),
          `#turn-${index + 1}`,
        );
        if (next) {
          meet(index);
          return;
        }
        // Folded away under one's eyes: its turn comes back into sight.
        const box = newest.current.place.scroller();
        const turn = root.current.querySelector(`#turn-${index + 1}`);
        if (
          box &&
          turn &&
          turn.getBoundingClientRect().top < box.getBoundingClientRect().top
        ) {
          newest.current.place.go(index, undefined, { stay: true });
        }
      },
      calls: (index, next) =>
        newest.current.place.keep(
          () =>
            setView((now) => ({
              ...now,
              calls: toggled(now.calls, index, next),
            })),
          `#turn-${index + 1}`,
        ),
      trace: (index) => newest.current.onTrace(index),
      link: (index) => newest.current.onCopyTurn(index),
    }),
    [root, meet],
  );
  // What the reading leads to is in the words.
  const act = useMemo(() => {
    const inWords = () => {
      setTold(false);
      if (newest.current.tab !== "words") {
        flushSync(() => newest.current.onTab("words"));
      }
    };
    return {
      go: (...args) => {
        inWords();
        newest.current.place.go(...args);
      },
      toWords: (...args) => {
        inWords();
        newest.current.place.toWords(...args);
      },
      toClaim: (...args) => newest.current.place.toClaim(...args),
    };
  }, []);
  const lang = langOf(session.reading);
  const shared = useMemo(
    () => ({
      model: steady,
      wide,
      lang,
      rows: place.rows,
      kept: held.turns,
      act,
    }),
    [steady, wide, lang, place.rows, held, act],
  );
  const isOpen = (index) =>
    (searching && found.turns.has(index)) ||
    isOpenAtFirst(view, home, index) !== view.but.has(index);

  const goTo = (index, options) => {
    if (tab !== "words") flushSync(() => onTab("words"));
    openTurn(index + 1);
    newest.current.place.go(index, undefined, options);
  };
  useImperativeHandle(ref, () => ({
    focusWords: place.focusWords,
    scroller: place.scroller,
    toEnd: place.toEnd,
    keep: place.keep,
    /** The turn before or after the one that is being read. */
    turnStep: (way) => {
      const at1 = exchanges.findIndex(({ index }) => index === reading);
      const next = exchanges[Math.max(0, at1) + way];
      if (next) goTo(next.index);
    },
    /** The place of the turn one is on. */
    reading: () => newest.current.reading,
    goTo,
    /** Takes back what the reading opened; false where nothing is open. */
    escape: () => {
      if (choosing) setChoosing(false);
      else if (told) {
        flushSync(() => setTold(false));
        place.comeBack();
      } else return false;
      return true;
    },
  }));

  // ---- What stands where ----
  const { figure, setFigure } = useScreenChoices();
  const listed = turns.length > 0 && (total ?? turns.length) > 1;
  const list = {
    exchanges,
    loaded,
    total,
    reading,
    found: searching ? found.turns : null,
    over,
    onGo: goTo,
    onLoad: (index) => {
      words.loadAt(index).catch(() => {});
    },
    onChoose: choosing ? (index) => choose.current?.(index) : null,
  };
  const foldable = !raw && turns.length > 1 && exchanges.some(isLong);
  const everyOpen = (view.all ?? home === null) && view.but.size === 0;
  const toggleAll = () =>
    place.keep(() =>
      setView((now) => ({ ...now, all: !everyOpen, but: NONE })),
    );
  const isThere = !waiting && status !== "failed";
  const noList = status === "failed" || (facts?.traces ?? total ?? 0) < 2;
  // Words that are not stored any more, of a conversation that is known.
  const isGone =
    ready && exchanges.length === 0 && Boolean(words.gone || session.reading);
  // The place of the reading is there with it, or held where the opener knows
  // that there is one; else nothing stands there, no gap and no word.
  const holds = awaitsReading || fromTopic;
  const comes =
    session.waiting ||
    Boolean(session.reading && !reading1) ||
    (awaitsReading && !drawn && status !== "failed");
  const isSaid = Boolean(reading1) || (holds && comes);
  const isBare = !isSaid && !given.length && (isThere ? !listed : noList);
  const detailList = <SessionDetails rows={details} />;
  const line = factsLine(facts, unit);
  const claim = isSaid && (
    <ReadingPlace
      projectId={projectId}
      reading={reading1}
      at={session.at}
      waiting={comes}
      held={holds}
      exchanges={exchanges}
      total={total}
      calls={calls}
      evalsUnread={evalsUnread}
      barred={!wide && isThere && home === null}
      told={told}
      onTold={setTold}
      hidden={isQuiet}
      one={unit}
      labels={labels}
      can={can}
      removal={removal}
      choosing={choosing}
      onChoosing={onChoosing}
      register={registerChoice}
      onOver={onOver}
      onLoadAll={words.full ? undefined : words.loadAll}
      onOpenTrace={onOpenTrace}
      say={say}
    />
  );
  // Beside the answers the reading is there only for who asks for it.
  const beside = isSaid && (
    <>
      {isQuiet && reading1 && (
        <p className="lead2">
          {"The AI's reading is hidden while you answer. "}
          <Press
            className="ref"
            onClick={() => place.keep(() => setAsksReading(true))}
          >
            Show
          </Press>
        </p>
      )}
      {wide && claim}
    </>
  );

  const column1 = (
    <section
      ref={column}
      className="claim"
      aria-label={`About this ${unit}`}
      // With answers the line of facts stands over the tabs, and has the room.
      data-beside={given.length ? undefined : (raw && "raw") || ""}
    >
      <div className="read">
        {claim}
        {wide && isThere && listed && (
          <TurnList {...list} figure={figure} onFigure={setFigure} />
        )}
        {wide && waiting && !noList && (
          <div className="turns" style={{ "--n": 5 }}>
            <div className="lh">
              <h3>Turns</h3>
            </div>
            <Grey />
          </div>
        )}
        {wide && <GivenAnswers given={given} />}
        {/* A session of one turn would leave the column empty: there its
            facts are spelled out, and the words keep their place. */}
        {wide && isBare && (
          <section className="details">
            <h3>Details</h3>
            {detailList}
          </section>
        )}
        {!wide && line.length > 0 && (
          <details className="details slim">
            <summary className="factline">
              <Iconify icon="solar:alt-arrow-right-linear" width={12} />
              <span>
                {[
                  ...line.slice(0, 4),
                  given.length > 0 && count(given.length, "answer"),
                ]
                  .filter(Boolean)
                  .join(" \u00b7 ")}
              </span>
            </summary>
            <GivenAnswers given={given} />
            {detailList}
          </details>
        )}
      </div>
      {wide && <Ways actions={actions} disabled={!isThere} />}
    </section>
  );

  return (
    <ReaderContext.Provider value={shared}>
      <div className="sheet" tabIndex={wide ? undefined : -1}>
        {wide && form ? form(beside) : column1}
        <div className="main">
          <SessionHead
            tab={tab}
            onTab={onTab}
            hasEvals={unit === "session"}
            evalCount={evalCount}
            onEvalsNear={onEvalsNear}
            hasWords={isThere && turns.length > 0}
            raw={raw}
            onRaw={onRaw}
            allOpen={wide && foldable ? everyOpen : null}
            onAll={toggleAll}
            onFind={() => onFinding(true)}
            find={
              finding
                ? {
                    query,
                    found,
                    current,
                    onQuery: applyQuery,
                    onStep: stepMatch,
                    onClose: () => onFinding(false),
                  }
                : null
            }
          />
          {/* A run or a call is one trace: there is no time between several. */}
          {tab === "words" && isThere && unit === "session" && (
            <SessionTimeline
              turns={exchanges}
              total={total}
              facts={facts}
              reading={reading}
              over={over}
              found={searching ? found.turns : null}
              onGo={goTo}
              asked={timeline}
            />
          )}
          {tab === "words" && isThere && finding && (
            <Reach
              words={words}
              typed={searching && found.id === null}
              none={searching && found.id === null && !found.total}
            />
          )}
          {tab === "words" ? (
            <div
              className="talk"
              role="tabpanel"
              id="session-panel-words"
              aria-label={`The ${unit}${isThere ? `, ${count(model.of, "turn")}` : ""}`}
              tabIndex={wide ? -1 : undefined}
              data-testid="session-conversation-stream"
              onCopy={(event) => {
                const text = selectedWords(
                  window.getSelection(),
                  event.currentTarget,
                );
                if (text === null) return;
                event.preventDefault();
                event.clipboardData.setData("text/plain", text);
              }}
            >
              {!wide && isThere && listed && (
                <TurnRail {...list}>
                  {choosing && (
                    <>
                      <span className="lab" role="status">
                        Which one broke?
                      </span>
                      <Press
                        className="text all"
                        onClick={() => onChoosing(false)}
                      >
                        Cancel
                      </Press>
                    </>
                  )}
                  {!choosing && foldable && (
                    <Press className="text all" onClick={toggleAll}>
                      {everyOpen ? "Fold replies" : "Show replies"}
                    </Press>
                  )}
                </TurnRail>
              )}
              {isGone ? (
                <div className="col">
                  <WordsGone
                    gone={words.gone ?? undefined}
                    reading={session.reading}
                    one={unit}
                  />
                </div>
              ) : (
                <SessionConversation
                  words={
                    ready && waiting ? { ...words, status: "waiting" } : words
                  }
                  made={model.at}
                  unit={unit}
                  projectId={projectId}
                  wide={wide}
                  raw={raw}
                  shown={inPage}
                  onShow={(from, to) =>
                    place.keep(() =>
                      setShown((now) => {
                        const next = new Set(now.size ? now : inPage);
                        for (let n = from; n <= to; n += 1) next.add(n);
                        return next;
                      }),
                    )
                  }
                  reading={reading}
                  home={home}
                  isOpen={isOpen}
                  callsOpen={view.calls}
                  finds={searching ? found.finds : null}
                  over={over}
                  soft={soft}
                  on={on}
                />
              )}
            </div>
          ) : (
            <div
              className="talk"
              role="tabpanel"
              id="session-panel-evals"
              aria-label="Evals"
              tabIndex={wide ? -1 : undefined}
              data-testid="session-evals"
            >
              <div className="col">
                <SessionEvalsList
                  sessionId={sessionId}
                  turns={exchanges}
                  onGo={goTo}
                  newTask={newTask}
                />
              </div>
            </div>
          )}
        </div>
      </div>
      {!wide && form?.(beside)}
    </ReaderContext.Provider>
  );
});
SessionBody.propTypes = {
  // The element of the whole screen.
  root: PropTypes.object.isRequired,
  // useSessionWords' answer (SessionWords in screenTypes).
  words: PropTypes.object.isRequired,
  unit: PropTypes.oneOf(["session", "run", "call"]),
  sessionId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  wide: PropTypes.bool,
  // What is kept of this session: `{view, shown, place, turns}`.
  held: PropTypes.object.isRequired,
  // The turn to open at: `{traceId, turn}`.
  at: PropTypes.object,
  tab: PropTypes.oneOf(["words", "evals"]).isRequired,
  onTab: PropTypes.func.isRequired,
  raw: PropTypes.bool,
  onRaw: PropTypes.func,
  finding: PropTypes.bool,
  onFinding: PropTypes.func.isRequired,
  query: PropTypes.string.isRequired,
  onQuery: PropTypes.func.isRequired,
  // The label form, in the place of the column: a function that is given what
  // stands above its labels.
  form: PropTypes.func,
  // useSessionReading's answer: the AI's reading, or that there is none.
  session: PropTypes.object.isRequired,
  // Opened from its topic: it opens where it broke.
  fromTopic: PropTypes.bool,
  // The opener knows that it was read: the reading's place is held.
  awaitsReading: PropTypes.bool,
  // The words are on the screen: other things may be asked for now.
  drawn: PropTypes.bool,
  // The project's words for the outcomes.
  labels: PropTypes.object,
  // Whether this person may answer the reading.
  can: PropTypes.bool,
  // A ref: the session somebody went to with J or K from another one's reading.
  judges: PropTypes.object,
  // Remove from topic, where the opener does it itself.
  removal: PropTypes.object,
  // Opens a trace by its id.
  onOpenTrace: PropTypes.func,
  given: PropTypes.array.isRequired,
  facts: PropTypes.object,
  details: PropTypes.array.isRequired,
  actions: PropTypes.array.isRequired,
  evalCount: PropTypes.number,
  // The whole session has, or may have, results that were not read yet.
  evalsUnread: PropTypes.bool,
  // Somebody comes near the Evals tab.
  onEvalsNear: PropTypes.func,
  newTask: PropTypes.string,
  // One column: the timeline was asked for.
  timeline: PropTypes.bool,
  onTrace: PropTypes.func.isRequired,
  onCopyTurn: PropTypes.func.isRequired,
  say: PropTypes.func.isRequired,
};

export default SessionBody;
