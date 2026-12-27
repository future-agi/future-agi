import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Divider,
  IconButton,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import { Link as RouterLink, useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { copyToClipboard } from "src/utils/utils";
import {
  firstTurns,
  MANY,
  noOf,
  readConversation,
  turnsAt,
} from "src/sections/projects/TracesDrawer/reader/conversationModel";
import { ReaderContext } from "src/sections/projects/TracesDrawer/reader/readerContext";
import {
  Press,
  Square,
} from "src/sections/projects/TracesDrawer/reader/ReaderParts";
import { readerSx } from "src/sections/projects/TracesDrawer/reader/readerStyles";
import {
  count,
  grouped,
  plain,
  same,
  tidy,
} from "src/sections/projects/TracesDrawer/reader/readerText";
import Turn, {
  LeftOut,
  Run,
} from "src/sections/projects/TracesDrawer/reader/ReaderTurn";
import useReaderPlace, {
  isLow,
  light,
  stillAt,
} from "src/sections/projects/TracesDrawer/reader/useReaderPlace";
import {
  cap,
  clock,
  dayOf,
  sameDay,
} from "src/sections/projects/TracesDrawer/reader/words";
import {
  Actions,
  AllReplies,
  Claim,
  Numbers,
  Rail,
  Stuck,
} from "src/sections/projects/TracesDrawer/reading/ReaderClaim";
import { VerdictProvider } from "src/sections/projects/TracesDrawer/reading/ReadingVerdict";
import {
  endingOf,
  isRead,
  nameOf,
  outcomeWords,
  reactionOf,
  sentenceOf,
  titleOf,
  wantedOf,
} from "src/sections/projects/TracesDrawer/reading/readingWords";
import { useVerdict } from "src/sections/projects/TracesDrawer/reading/verdictContext";
import {
  isQuiet,
  isWrong,
} from "src/sections/projects/TracesDrawer/reading/verdictModel";
import { verdictSx } from "src/sections/projects/TracesDrawer/reading/verdictStyles";
import {
  brokeNow,
  stateWords,
} from "src/sections/projects/TracesDrawer/reading/verdictWords";
import ReaderList from "./ReaderList";
import { awayWords } from "./useConversationWalk";

// One conversation, read beside what its reading found: the same component
// for the topic page's drawer and the map's. The claim stands at the left,
// the words at the right, opened at the reply that broke; in a narrow drawer
// both share one column. It holds no data of its own: the drawer around it
// brings the answer of the transcript endpoint, the list the person came
// from and what can be done with the conversation.

const WIDE = 900;
const TIGHT = 440;
// Opened counts what was in sight for a second or was scrolled, not what one
// ran past.
const SEEN_MS = 1000;

const toggled = (set, one) => {
  const next = new Set(set);
  if (!next.delete(one)) next.add(one);
  return next;
};

// ---- Two columns or one: by the drawer's own width, never the window's ----

function useWidth(root, size) {
  const [width, setWidth] = useState(() =>
    typeof window === "undefined"
      ? size
      : Math.min(size, window.innerWidth || size),
  );
  useLayoutEffect(() => {
    const look = () => {
      if (root.current?.clientWidth) setWidth(root.current.clientWidth);
    };
    look();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(look);
    observer.observe(root.current);
    return () => observer.disconnect();
  }, [root]);
  return { wide: width >= WIDE, tight: width < TIGHT };
}

// ---- The bar ----

function Bar({
  wide,
  walk,
  names,
  onStep,
  onList,
  listOpen,
  topicName,
  title,
  one,
  gone,
  observe,
  copyLink,
  menu,
  onClose,
}) {
  const [anchor, setAnchor] = useState(null);
  const inList = walk && walk.index !== null;
  let place = "";
  let spoken = "";
  if (inList && walk.index < 0) {
    place = awayWords(walk.away);
    spoken = place;
  } else if (inList) {
    // What Next goes through is said where it is counted.
    const which = walk.badly ? " that ended badly" : "";
    place = `${grouped(walk.index + 1)} of ${grouped(walk.total)}${which}`;
    spoken = `Conversation ${walk.index + 1} of ${walk.total}${which}`;
  }
  const step = (d, id, icon, word, key, name) => (
    <Tooltip title={`${word} (${key})${name ? `: ${name}` : ""}`} arrow>
      {/* A disabled button gives its tooltip no event. */}
      <span>
        <Button
          variant="outlined"
          color="inherit"
          size="medium"
          disabled={!id}
          data-step={d}
          startIcon={<Iconify icon={icon} width={14} />}
          aria-keyshortcuts={key}
          aria-label={name ? `${d < 0 ? "Prev" : "Next"}: ${name}` : undefined}
          onClick={(event) => onStep(d, event.detail === 0)}
        >
          {d < 0 ? "Prev" : "Next"}
        </Button>
      </span>
    </Tooltip>
  );
  const items = [
    ...(wide ? [] : menu.actions),
    ...(!wide && menu.actions.length ? [null] : []),
    ...(!wide && copyLink
      ? [{ id: "link", text: "Copy link", onClick: () => copyLink() }]
      : []),
    ...(!wide && observe
      ? [{ id: "observe", text: "Open in Observe", to: observe }]
      : []),
    ...menu.more,
  ];
  return (
    <header className="bar">
      {walk && (
        <>
          {step(
            -1,
            walk.prevId,
            "solar:alt-arrow-up-linear",
            "Previous",
            "K",
            names.prev,
          )}
          {step(
            1,
            walk.nextId,
            "solar:alt-arrow-down-linear",
            "Next",
            "J",
            names.next,
          )}
          {inList && (
            <Press
              className="nth"
              data-keeps=""
              aria-expanded={listOpen}
              aria-label={`${spoken}: show the list`}
              onClick={onList}
            >
              <span>{place}</span>
              <Iconify icon="solar:alt-arrow-down-linear" width={12} />
            </Press>
          )}
        </>
      )}
      <span className="topic" title={topicName || undefined}>
        {topicName && !same(topicName, title) ? topicName : ""}
      </span>
      {!gone && wide && copyLink && (
        <Tooltip title="Copy link" arrow>
          <IconButton
            size="small"
            aria-label="Copy link"
            onClick={() => copyLink()}
          >
            <Iconify icon="solar:link-linear" width={16} />
          </IconButton>
        </Tooltip>
      )}
      {!gone && wide && observe && (
        <Tooltip title="Open in Observe" arrow>
          <IconButton
            size="small"
            component={RouterLink}
            to={observe}
            aria-label={`Open this ${one} in Observe`}
          >
            <Iconify icon="solar:square-top-down-linear" width={16} />
          </IconButton>
        </Tooltip>
      )}
      {!gone && items.length > 0 && (
        <>
          <IconButton
            size="small"
            data-keeps=""
            aria-label="More"
            aria-haspopup="menu"
            aria-expanded={Boolean(anchor)}
            onClick={(event) => setAnchor(event.currentTarget)}
          >
            <Iconify icon="solar:menu-dots-bold" width={16} />
          </IconButton>
          <Menu
            open={Boolean(anchor)}
            anchorEl={anchor}
            onClose={() => setAnchor(null)}
          >
            {items.map((item, k) =>
              item ? (
                <MenuItem
                  key={item.id}
                  disabled={item.busy}
                  {...(item.to ? { component: RouterLink, to: item.to } : null)}
                  onClick={() => {
                    setAnchor(null);
                    item.onClick?.();
                  }}
                >
                  {item.text}
                </MenuItem>
              ) : (
                <Divider key={`line-${String(k)}`} />
              ),
            )}
          </Menu>
        </>
      )}
      <Tooltip title="Close (Esc)" arrow>
        <IconButton size="small" aria-label="Close (Esc)" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Tooltip>
    </header>
  );
}
Bar.propTypes = {
  wide: PropTypes.bool,
  walk: PropTypes.object,
  names: PropTypes.object,
  onStep: PropTypes.func,
  onList: PropTypes.func,
  listOpen: PropTypes.bool,
  topicName: PropTypes.string,
  title: PropTypes.string,
  one: PropTypes.string,
  gone: PropTypes.bool,
  observe: PropTypes.string,
  copyLink: PropTypes.func,
  menu: PropTypes.object,
  onClose: PropTypes.func,
};

// ---- The words ----

// The words of a conversation that are not stored, or can't be shown: which
// of the two it is, and what the reading quoted of them.
const NUMBER = ["", "", "Two", "Three"];
function NoWords({ model }) {
  const cant = Boolean(model.data.content_unavailable);
  const { diagnosis, ev } = model;
  const of = diagnosis?.metrics?.turns;
  const at = diagnosis?.broke_turn;
  const kept =
    ev.length === 1
      ? "One quote the reading kept is"
      : `${NUMBER[ev.length] || ev.length} quotes the reading kept are`;
  return (
    <div className="gone">
      <p className="lead">
        {cant
          ? `This ${model.one}'s text can't be shown.`
          : `The words of this ${model.one} are no longer stored.`}
      </p>
      <p>
        {cant && "Not all of it can be read, so none of it is shown. "}
        {ev.length > 0 && `${kept} all there is to check it against.`}
        {!ev.length && !model.unread && "The reading kept no quote either."}
      </p>
      {model.failed && at > 0 && of > 1 && (
        <p>{`By the reading it broke in turn ${at} of ${of}.`}</p>
      )}
      {ev.length > 0 && (
        <ol className="kept">
          {ev.map((v) => (
            <li key={v.n}>
              <Square n={v.n} />
              <span>
                <span dir="auto">{tidy(v.q)}</span>
                {v.turn > 0 && of > 1 && (
                  <span className="dim">{`turn ${v.turn}`}</span>
                )}
              </span>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}
NoWords.propTypes = { model: PropTypes.object.isRequired };

function Ending({ model, shown, nextName, onNext, children }) {
  const last = model.turns.at(-1);
  const silent =
    last && model.brokeAt === last.n && Boolean(model.msgs.at(-1).broke);
  let words = "";
  if (last && shown) {
    const first = model.turns[0].at || last.at;
    const day =
      last.at && !sameDay(last.at, first) ? `${dayOf(last.at)}, ` : "";
    words = silent
      ? "Nothing came after this reply."
      : `The ${model.one} ends here${last.at ? `, ${day}${clock(last.at)}` : ""}.`;
  }
  return (
    <footer className="end" dir="ltr">
      {words && (
        <p>
          {words}
          {model.mended &&
            ` It counts as ${outcomeWords(model.outcome, model.labels).toLowerCase()}; the reading does not say in which turn.`}
        </p>
      )}
      {children}
      {onNext && (
        <Button
          variant="outlined"
          color="inherit"
          size="medium"
          data-step={1}
          startIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
          onClick={(event) => onNext(event.detail === 0)}
        >
          <span className="nx">
            {nextName ? (
              <>
                {"Next: "}
                <bdi>{nextName}</bdi>
              </>
            ) : (
              "Next conversation"
            )}
          </span>
        </Button>
      )}
    </footer>
  );
}
Ending.propTypes = {
  model: PropTypes.object.isRequired,
  shown: PropTypes.bool,
  nextName: PropTypes.string,
  onNext: PropTypes.func,
  children: PropTypes.node,
};

const Words = React.memo(function Words({ model, wide, view, allOpen, end }) {
  const N = model.turns.length;
  const rows = [];
  let runs = 0;
  // In two columns the button for all replies stands where they fold: after
  // the turn that broke, else before the others.
  const all = wide && N > 1 && (
    <div key="all" className={`allrow${model.home === N ? " first" : ""}`}>
      <AllReplies allOpen={allOpen} />
    </div>
  );
  if (all && model.home === N) rows.push(all);
  for (let n = 1; n <= N; n += 1) {
    if (view.shown.has(n)) {
      const x = model.turns[n - 1];
      if (x.msgs[0].omitted_before > 0) {
        rows.push(<LeftOut key={`left-${n}`} message={x.msgs[0]} />);
      }
      rows.push(
        <Turn
          key={n}
          x={x}
          view={view}
          begins={wide}
          after={view.shown.has(n - 1)}
        />,
      );
      if (all && n === model.home && n < N) rows.push(all);
    } else {
      let last = n;
      while (last + 1 <= N && !view.shown.has(last + 1)) last += 1;
      let place = "between";
      if (last < model.home) place = "before";
      else if (last === N) place = "after";
      const ask = model.msgs.find((message) => message.role === "user");
      // Counted, not named by its turns: it stays the same run while turns
      // leave it at either end.
      runs += 1;
      rows.push(
        <Run
          key={`run-${runs}`}
          from={n}
          to={last}
          place={place}
          first={!wide && n === 1 ? plain(ask?.text).slice(0, 120) : ""}
        />,
      );
      n = last;
    }
  }
  return (
    <div className="col">
      {N ? rows : <NoWords model={model} />}
      {end}
    </div>
  );
});
Words.propTypes = {
  model: PropTypes.object.isRequired,
  wide: PropTypes.bool,
  view: PropTypes.object.isRequired,
  allOpen: PropTypes.bool,
  end: PropTypes.node,
};

const startView = (model, wide, startAt) => {
  const shown = new Set(firstTurns(model, wide));
  if (startAt) {
    const last = Math.min(model.turns.length, startAt + 6);
    for (let n = Math.max(1, startAt - 3); n <= last; n += 1) shown.add(n);
  }
  const open = new Set([startAt, model.home].filter(Boolean));
  if (model.mended && shown.has(model.turns.length)) {
    open.add(model.turns.length);
  }
  return {
    // The turns in the page, whether the others come in as one scrolls to
    // them, the replies read in full, long messages and replies unfolded,
    // replies as written, lists of tool calls unfolded, calls opened or
    // closed, folds opened inside a reply.
    shown,
    all: false,
    open,
    whole: new Set(),
    raw: new Set(),
    steps: new Set(),
    tools: new Set(),
    folds: new Map(),
    full: false,
  };
};

// A conversation one comes back to is drawn as it was left; where a great
// many turns had come in, those around the place one was at.
const viewAgain = (model, { view, reading }) =>
  view.shown.size > 2 * MANY
    ? { ...view, shown: new Set(turnsAt(model, reading)) }
    : view;

// Everything but the words that are open: one conversation, from its opening
// to the next one.
const Body = React.forwardRef(function Body(
  {
    model,
    wide,
    kept,
    startTurn,
    takeFocus,
    actions,
    moved,
    observe,
    copyLink,
    nextName,
    onNext,
    onMoved,
    say,
  },
  ref,
) {
  const navigate = useNavigate();
  const sheet = useRef(null);
  // The reader's own element, found from inside: what is measured before the
  // first paint runs before the reader's ref is set.
  const root = useMemo(
    () => ({
      get current() {
        return sheet.current?.closest(".reader") ?? null;
      },
    }),
    [],
  );
  const startAt = useMemo(
    () => model.turns.find((x) => x.no === startTurn)?.n ?? null,
    [model, startTurn],
  );
  const [view, setView] = useState(() =>
    kept.view ? viewAgain(model, kept) : startView(model, wide, startAt),
  );
  kept.view = view;
  const [told, setTold] = useState(false);
  const { reading, place } = useReaderPlace({
    root,
    model,
    wide,
    view,
    setView,
    told,
    setTold,
    kept,
    startAt: kept.top !== undefined || kept.carry ? null : startAt,
    say,
  });
  kept.reading = reading;
  const allOpen = model.turns.every(
    (x) => view.open.has(x.n) && (view.all || view.shown.has(x.n)),
  );

  // The same object for as long as the conversation is open: what it calls
  // is the newest.
  const latest = useRef(null);
  latest.current = { place, view, allOpen, observe, copyLink, reading, model };
  const canObserve = Boolean(observe);
  const canCopy = Boolean(copyLink);
  const act = useMemo(() => {
    const at = () => latest.current;
    const turnOf = (message) => `#turn-${message.x}`;
    const change = (anchor, key, one, more) =>
      at().place.keep(
        anchor,
        (was) => ({ ...was, [key]: toggled(was[key], one) }),
        more,
      );
    return {
      go: (n, side, focus) => at().place.go(n, { at: side, focus }),
      // A line of the turns goes there and opens its reply; the arrow keys
      // and the scroll only move the light.
      openTurn: (n, stay) =>
        at().place.go(n, {
          open: true,
          focus: stay ? `[data-go="${n}"]` : undefined,
        }),
      toWords: (v, options) => at().place.toWords(v, options),
      toClaim: (v, el, options) => at().place.toClaim(v, el, options),
      openReply: (n) => {
        const anchor = `#turn-${n}`;
        at().place.keep(
          anchor,
          (was) => ({ ...was, open: new Set(was.open).add(n) }),
          { focus: `${anchor} .foot .more, ${anchor} .foot .text` },
        );
      },
      closeReply: (n) => {
        const anchor = `#turn-${n}`;
        change(anchor, "open", n, {
          focus: `${anchor} .reply .more, ${anchor} .reply .folded`,
          show: true,
        });
      },
      toggleWhole: (message) =>
        change(turnOf(message), "whole", message.index, {
          show: at().view.whole.has(message.index),
        }),
      toggleRaw: (message) => change(turnOf(message), "raw", message.index),
      toggleTool: (message) => change(turnOf(message), "tools", message.index),
      showSteps: (n) =>
        change(`#turn-${n}`, "steps", n, { focus: `#turn-${n} .tool .head` }),
      openFold: (message, key) =>
        at().place.keep(turnOf(message), (was) => {
          const folds = new Map(was.folds);
          folds.set(message.index, new Set(folds.get(message.index)).add(key));
          return { ...was, folds };
        }),
      showTurns: (from, to) => {
        const before = to < at().model.home;
        const anchor = before ? to + 1 : from - 1;
        at().place.keep(
          `#turn-${anchor}`,
          (was) => {
            const shown = new Set(was.shown);
            for (let n = from; n <= to; n += 1) shown.add(n);
            return { ...was, shown };
          },
          { focus: `#turn-${before ? to : from}` },
        );
      },
      toggleAll: () => {
        const { model: m, allOpen: all, reading: n } = at();
        const every = m.turns.map((x) => x.n);
        at().place.keep(`#turn-${n}`, (was) => ({
          ...was,
          open: new Set(all ? [m.home] : every),
          shown: new Set(turnsAt(m, n)),
          all: !all,
        }));
      },
      toggleEnding: () => setView((was) => ({ ...was, full: !was.full })),
      toggleTold: () => {
        if (!at().place.untell(true)) setTold(true);
      },
      openObserve: canObserve ? () => navigate(at().observe) : null,
      copyLink: canCopy ? (no) => at().copyLink(no) : null,
    };
  }, [navigate, canObserve, canCopy]);

  useImperativeHandle(ref, () => ({
    /** Closes what lies over the words; false when nothing did. */
    escape: () => place.untell(true),
    focusWords: place.focusWords,
    scroller: place.scroller,
    toEnd: place.toEnd,
    /** A click elsewhere closes the claim that was opened in place. */
    leave: () => place.untell(false),
    told,
  }));

  // The part that scrolls holds the focus after opening and after every
  // change of conversation: then Space, Page Down, the arrows, Home and End
  // move the words with no code of ours.
  useLayoutEffect(() => {
    if (takeFocus.current) place.focusWords();
    takeFocus.current = true;
    // Only when the conversation is opened.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const N = model.turns.length;
  const shared = useMemo(() => ({ model, wide, act }), [model, wide, act]);
  const end = useMemo(
    () => (
      <Ending
        model={model}
        shown={view.shown.has(N)}
        nextName={nextName}
        onNext={onNext}
      >
        {!wide && (
          <div className="claimed">
            <Numbers />
            {(actions.length > 0 || moved) && (
              <Actions actions={actions} moved={moved} />
            )}
          </div>
        )}
      </Ending>
    ),
    [model, view.shown, N, nextName, onNext, wide, actions, moved],
  );
  const brokeAt = brokeNow(model, useVerdict());
  const region = `The ${model.one}${N ? `, ${count(model.of, "turn")}` : ""}${brokeAt ? `, broke in turn ${noOf(model, brokeAt)}` : ""}`;
  const scrolled = useRef(null);
  scrolled.current = (event) => {
    if (event.target === place.scroller()) place.onScroll(onMoved);
  };
  useEffect(() => {
    const box = root.current;
    const listener = (event) => scrolled.current(event);
    box.addEventListener("scroll", listener, { capture: true, passive: true });
    return () => box.removeEventListener("scroll", listener, true);
  }, [root]);
  return (
    <ReaderContext.Provider value={shared}>
      {!wide && <Stuck told={told} />}
      <div className="sheet" ref={sheet} tabIndex={wide ? undefined : -1}>
        <Claim
          reading={reading}
          full={view.full}
          actions={actions}
          moved={moved}
        />
        <div
          className="talk"
          role="region"
          aria-label={region}
          tabIndex={wide ? -1 : undefined}
        >
          {!wide && N > 1 && <Rail reading={reading} allOpen={allOpen} />}
          <Words
            model={model}
            wide={wide}
            view={view}
            allOpen={allOpen}
            end={end}
          />
        </div>
      </div>
    </ReaderContext.Provider>
  );
});
Body.propTypes = {
  model: PropTypes.object.isRequired,
  wide: PropTypes.bool,
  // Where this conversation keeps its place and its folds.
  kept: PropTypes.object.isRequired,
  startTurn: PropTypes.number,
  // Whether the words take the focus when they are there.
  takeFocus: PropTypes.object.isRequired,
  actions: PropTypes.array.isRequired,
  moved: PropTypes.object,
  observe: PropTypes.string,
  copyLink: PropTypes.func,
  nextName: PropTypes.string,
  onNext: PropTypes.func,
  onMoved: PropTypes.func,
  say: PropTypes.func.isRequired,
};

// ---- Waiting, failed and gone ----

const Grey = ({ width, height = 12 }) => (
  <i className="sk" style={{ width, height }} />
);
Grey.propTypes = { width: PropTypes.string, height: PropTypes.number };
const WIDTHS = ["78%", "52%", "88%", "40%", "70%", "46%"];

/** What the row of the list knows of a conversation stands from the first
 * paint, so nothing moves when its words arrive. */
function Waiting({
  known,
  one,
  labels,
  wide,
  height,
  actions,
  failed,
  onRetry,
  late,
}) {
  const diagnosis = known?.diagnosis;
  const read = known && isRead(diagnosis);
  const title = read ? titleOf(diagnosis, known.outcome, labels) : "";
  const wanted = read ? wantedOf(diagnosis) : "";
  const ending = read
    ? endingOf({
        diagnosis,
        outcome: known.outcome,
        labels,
        title,
        reaction: reactionOf(diagnosis).text,
      })
    : null;
  const turns = diagnosis?.metrics?.turns ?? 0;
  const quotes = diagnosis?.quotes?.length ?? 0;
  // The grey words begin where every break stands.
  const sky = wide && !isLow() ? stillAt(height || 900) - 56 : 12;
  return (
    <div className="sheet" tabIndex={wide ? undefined : -1}>
      <section className="claim" aria-labelledby="reader-title">
        <div className="read">
          {title ? (
            <>
              <h2 id="reader-title" dir="auto">
                {title}
              </h2>
              <p className="why" id="reader-why" dir="auto">
                {sentenceOf(diagnosis, one)}
              </p>
              <div className="review">
                <p className="state" id="reader-state">
                  {stateWords(diagnosis.verdict, diagnosis.broke_turn)}
                </p>
              </div>
            </>
          ) : (
            <>
              <h2 id="reader-title" className="sr">
                {failed ? `This ${one}` : `Loading the ${one}`}
              </h2>
              {!failed && (
                <div className="wait" aria-hidden="true">
                  <Grey width="70%" height={18} />
                  <Grey width="96%" />
                  <Grey width="58%" />
                </div>
              )}
            </>
          )}
          {(wanted || ending) && (
            <dl>
              {wanted && (
                <div>
                  <dt>Wanted</dt> <dd dir="auto">{wanted}</dd>
                </div>
              )}
              {ending && (
                <div>
                  <dt>{ending.label}</dt>{" "}
                  <dd>
                    {[
                      ending.outcome &&
                        `${ending.outcome}${ending.even ? ", even though it broke" : ""}.`,
                      ending.user,
                    ]
                      .filter(Boolean)
                      .join(" ")}
                  </dd>
                </div>
              )}
            </dl>
          )}
          {wide && !failed && (turns > 1 || (turns > 0 && quotes > 0)) && (
            <div className="turns">
              <div className="lh">
                <h3>{count(turns, "turn")}</h3>
              </div>
              <div className="wait" aria-hidden="true">
                {Array.from(
                  { length: Math.min(turns + quotes, 12) },
                  (_, k) => (
                    <Grey key={k} width={WIDTHS[k % WIDTHS.length]} />
                  ),
                )}
              </div>
            </div>
          )}
        </div>
        {wide && actions.length > 0 && (
          <div className="ways">
            <Actions actions={actions} />
          </div>
        )}
      </section>
      <div
        className="talk"
        tabIndex={wide ? -1 : undefined}
        role={failed ? "region" : undefined}
        aria-label={failed ? "Conversation unavailable" : undefined}
      >
        {/* The room of the turns' numbers, so nothing moves when they come. */}
        {!wide && !failed && turns > 1 && (
          <div className="rail" aria-hidden="true">
            <span className="lab">Turn</span>
            <Grey width="60%" />
          </div>
        )}
        {failed ? (
          <div className="col">
            <div className="gone">
              <p className="lead">Conversation unavailable</p>
              <p>{`This ${one} couldn't be read right now.`}</p>
              <Button
                variant="outlined"
                color="inherit"
                size="medium"
                onClick={onRetry}
              >
                Retry
              </Button>
            </div>
          </div>
        ) : (
          <div
            className={`col wait${late ? " late" : ""}`}
            style={{ paddingTop: sky }}
            role="status"
            aria-busy="true"
            aria-label="Loading the conversation"
          >
            <div className="ask">
              <i className="sk bubble" />
            </div>
            {["100%", "96%", "99%", "91%", "38%"].map((width) => (
              <Grey key={width} width={width} />
            ))}
            <div className="ask">
              <i className="sk bubble" style={{ width: 180 }} />
            </div>
            <Grey width="70%" />
          </div>
        )}
      </div>
    </div>
  );
}
Waiting.propTypes = {
  known: PropTypes.object,
  one: PropTypes.string,
  labels: PropTypes.object,
  wide: PropTypes.bool,
  height: PropTypes.number,
  actions: PropTypes.array.isRequired,
  failed: PropTypes.bool,
  onRetry: PropTypes.func,
  late: PropTypes.bool,
};

const Gone = ({ message, one }) => (
  <div className="sheet bare">
    <div className="talk" tabIndex={-1}>
      <div className="col">
        <div className="gone">
          <h2 className="lead" id="reader-title">
            No retained transcript
          </h2>
          <p>{message || `This ${one} is no longer available.`}</p>
        </div>
      </div>
    </div>
  </div>
);
Gone.propTypes = { message: PropTypes.string, one: PropTypes.string };

// ---- The reader ----

/** Whether a tooltip stands open because the keyboard is on what it belongs
 * to: Escape closes that first. One the mouse opened is nothing one has to
 * leave: it goes with whatever Escape closes. */
const tipOfFocus = () => {
  const el = document.activeElement;
  return (
    Boolean(el?.closest(".reader")) &&
    Boolean(document.querySelector(".MuiTooltip-popper")) &&
    el.matches("button, a, span[tabindex]") &&
    el.matches(":focus-visible")
  );
};
// A tooltip listens for Escape on the document, which a key taken for
// something else, or by the dialog, never reaches: it is told by itself.
let telling = false;
const closeTips = () => {
  if (!document.querySelector(".MuiTooltip-popper")) return;
  telling = true;
  document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
  telling = false;
};
const typing = (el) =>
  /^(INPUT|TEXTAREA|SELECT)$/.test(el?.tagName) || el?.isContentEditable;
/** "7 of 108: ", for a conversation that is in the list. */
const placeOf = (index, total) =>
  index >= 0 && index !== null ? `${index + 1} of ${total}: ` : "";

/**
 * `status`: "loading", "failed", "gone" or "ready" (then `data` is the
 * transcript endpoint's answer). `known` is the conversation's row in the
 * list, shown while it loads. `walk` (useConversationWalk) with `onOpen(id)`
 * gives it Prev, Next, J, K and the list; without it, as on the map, there
 * is no order to walk in. `walk.badly` says that it goes only through those
 * that ended badly, `walk.onBadly(next)` changes it. `actions` are what can be done with it, the one
 * marked `quiet` at the right.
 */
export default function ConversationReader({
  id,
  status,
  data = null,
  verdict = null,
  message,
  known = null,
  one = "session",
  labels,
  topicName,
  size = 960,
  startTurn = null,
  walk = null,
  opened,
  onOpened,
  onOpen,
  actions,
  more,
  moved = null,
  copyLink,
  onRetry,
  onClose,
}) {
  const root = useRef(null);
  const body = useRef(null);
  const { wide, tight } = useWidth(root, size);
  const [live, setLive] = useState("");
  const [listOpen, setListOpen] = useState(false);
  const openedFrom = useRef(null);
  const mover = useRef(null);
  // Where each conversation was left, for as long as the drawer is open.
  const places = useRef(new Map());
  const takeFocus = useRef(true);
  const first = useRef(id);
  const ready = status === "ready" && data;
  const model = useMemo(
    () => (ready ? readConversation(data, { labels }) : null),
    [ready, data, labels],
  );
  // The same words again are said again only when they differ somewhere.
  const say = useCallback(
    (words) => setLive((was) => (was === words ? `${words}\u00a0` : words)),
    [],
  );

  const kept = () => {
    const was = places.current.get(id);
    // When the drawer goes from two columns to one, by a zoom or a tablet that
    // is turned, what was open stays open, and whoever has read on stays at
    // that turn; else the conversation opens anew in the other layout.
    if (!was || was.wide !== wide) {
      const { view, reading, part, still } = was ?? {};
      const read = still === false && { reading, part };
      places.current.set(id, {
        wide,
        view,
        ...(read && {
          reading,
          carry: { kind: "carry", n: reading, part },
        }),
      });
    }
    return places.current.get(id);
  };

  const { index = null, total = 0 } = walk ?? {};
  const passing = useRef(false);
  useEffect(() => {
    if (!model || first.current === id) return;
    // The dialog says the first one itself, when it opens.
    const have = model.ev.filter((v) => v.msg).length;
    const missing =
      model.msgs.length && have < model.ev.length
        ? ` ${have} of ${model.ev.length} quotes found in the text.`
        : "";
    first.current = null;
    // In the list its row has the focus and says as much.
    if (!passing.current) {
      setLive(`${placeOf(index, total)}${model.title}. ${model.why}${missing}`);
    }
  }, [model, id, index, total]);
  // One that can't be read says so, also the first, for the dialog has no
  // words for it; and what stands in its place takes the focus.
  const missed = status === "failed" || status === "gone";
  const name =
    known && status === "failed"
      ? `${titleOf(known.diagnosis, known.outcome, labels)}. `
      : "";
  useEffect(() => {
    if (!missed) return;
    first.current = null;
    if (passing.current) return;
    setLive(
      `${placeOf(index, total)}${name}${status === "gone" ? "No retained transcript" : "Conversation unavailable"}.`,
    );
    if (takeFocus.current) {
      root.current
        ?.querySelector(".talk[tabindex], .sheet[tabindex]")
        ?.focus({ preventScroll: true });
    }
  }, [missed, status, id, index, total, name]);

  // Passing a conversation on the way through the list does not open it.
  const seen = useCallback(() => {
    if (ready) onOpened?.(id);
  }, [ready, onOpened, id]);
  useEffect(() => {
    if (!ready || passing.current) return undefined;
    const timer = setTimeout(seen, SEEN_MS);
    return () => clearTimeout(timer);
  }, [ready, seen]);

  const open = (to, { stay = false, pass = false } = {}) => {
    if (!to) return;
    passing.current = pass;
    takeFocus.current = !stay;
    first.current = null;
    onOpen(to);
  };
  // `stay`: pressed with the keyboard, the button keeps the focus. A key or
  // the mouse goes on reading.
  const step = (d, stay = false) => {
    if (!walk) return;
    if (listOpen) {
      mover.current?.(d);
      return;
    }
    open(d > 0 ? walk.nextId : walk.prevId, { stay });
  };
  const focusList = () =>
    root.current?.querySelector(".nth")?.focus({ preventScroll: true });
  const closeList = ({ back = false, undo = false } = {}) => {
    setListOpen(false);
    passing.current = false;
    const was = openedFrom.current;
    if (undo && was.badly !== walk.badly) walk.onBadly(was.badly);
    if (undo && was.id !== id) open(was.id, { stay: true });
    else seen();
    if (back) focusList();
  };
  const toggleList = () => {
    if (listOpen) {
      closeList({ back: true });
      return;
    }
    openedFrom.current = { id, badly: walk.badly };
    seen();
    setListOpen(true);
  };

  // The keys, for as long as the drawer is in front. They are taken before
  // the drawer sees them: Escape closes what lies over the words first.
  const onKey = (event) => {
    if (telling) return;
    const { target } = event;
    const inside = root.current?.contains(target);
    if (!inside && target !== document.body && !target.contains?.(root.current))
      return;
    const space = event.key === " ";
    if (event.altKey || event.ctrlKey || (event.shiftKey && !space)) return;
    if (typing(target)) return;
    const take = () => {
      event.preventDefault();
      event.stopPropagation();
    };
    const key = event.key.toLowerCase();
    // The keys for either end of the words, on a Mac the arrows as well.
    const end = event.metaKey
      ? { arrowup: -1, arrowdown: 1 }[key]
      : { home: -1, end: 1 }[key];
    if (event.metaKey && !end) return;
    if (key === "escape") {
      if (listOpen) {
        // Back to the conversation the list was opened from; Enter or a
        // click takes the one in sight.
        take();
        closeTips();
        closeList({ back: true, undo: true });
      } else if (tipOfFocus()) {
        // The focus stays on its line.
        take();
        closeTips();
      } else if (body.current?.escape()) {
        take();
        closeTips();
      }
      return;
    }
    if (key === "j" || key === "k") {
      if (!walk) return;
      take();
      step(key === "j" ? 1 : -1);
      return;
    }
    const sc = body.current?.scroller();
    if (!sc || listOpen) return;
    // These have keys, or a scroll, of their own.
    if (target.closest?.(".turns ol, .rail ol, pre")) return;
    const claim = target.closest?.(".claim");
    if (claim && claim.scrollHeight > claim.clientHeight + 2) return;
    if (end && body.current.toEnd(end)) {
      take();
      return;
    }
    // The keys that scroll reach the words also from the bar and from a
    // claim that does not scroll itself.
    if (event.metaKey || sc.contains(target)) return;
    // On a button Space is the button's.
    if (space && target.closest?.("button, a, [tabindex='0']")) return;
    const by = {
      " ": sc.clientHeight * (event.shiftKey ? -0.9 : 0.9),
      pagedown: sc.clientHeight * 0.9,
      pageup: -sc.clientHeight * 0.9,
      arrowdown: 40,
      arrowup: -40,
      home: -1e7,
      end: 1e7,
    }[key];
    if (by === undefined) return;
    take();
    sc.scrollBy?.({ top: by });
  };
  const newest = useRef(onKey);
  newest.current = onKey;
  useEffect(() => {
    const listener = (event) => newest.current(event);
    document.addEventListener("keydown", listener, true);
    return () => document.removeEventListener("keydown", listener, true);
  }, []);

  // A quote and its letter are lit together, wherever the pointer or the
  // focus is on one of the two.
  const onPoint = (event) => {
    const one = event.target.closest?.("[data-v]");
    light(root.current, one ? one.dataset.v : null);
  };
  const onClick = (event) => {
    const { target } = event;
    const button = target.closest("button, a");
    const quote = !button && target.closest(".q[data-v]:not(.door)");
    if (listOpen && !target.closest(".list, .nth")) closeList();
    const inClaim = target.closest(".stuck");
    if (body.current?.told && !inClaim && !quote && !button) {
      body.current.leave();
    }
    if (quote && !String(window.getSelection?.() ?? "")) {
      const v = quote.dataset.v;
      root.current
        .querySelector(`[data-m] .fn[data-v="${v}"][data-to="claim"]`)
        ?.click();
      return;
    }
    if (button?.matches(".md-copy")) say("Code copied");
    // Pressed with the mouse a button gives the focus back, one inside the
    // words to its turn, every other to the part that scrolls: then Space
    // and Page Down read on and never press it a second time. Pressed with a
    // key it keeps it.
    if (!button || event.detail === 0 || button.closest("[data-keeps], .list"))
      return;
    // A letter and a quoted line put the focus where they lead themselves.
    if (button.closest("[data-v], .stuck")) return;
    const turn = button.closest(".turn");
    if (turn) turn.focus({ preventScroll: true });
    else body.current?.focusWords();
  };

  const title =
    model?.title ??
    (known ? titleOf(known.diagnosis, known.outcome, labels) : "");
  const observe =
    data?.links?.session_url || data?.links?.trace_url || undefined;
  // What waits there; where that has the name of this one, what its user
  // asked tells the two apart.
  const nameAt = (d) => {
    if (!walk || index === null) return "";
    // One that is not in the list stands before the next that is.
    const { stand = 0 } = walk;
    const at = index < 0 ? stand + Math.min(0, d) : index + d;
    const row = walk.rowAt(at);
    if (!row) return "";
    const named = nameOf(row.diagnosis, { ask: row.ask, id: row.unit_id, one });
    return (same(named, title) && plain(row.ask).slice(0, 80)) || named;
  };
  const hasNext = Boolean(walk?.nextId);
  const goNext = useRef(null);
  goNext.current = (stay) => step(1, stay);
  const onNext = useMemo(
    () => (hasNext ? (stay) => goNext.current(stay) : null),
    [hasNext],
  );
  // What confirms a copy on the screen stands outside the drawer, which hides
  // everything else from a screen reader: it is said in here as well.
  const copy = useRef(null);
  copy.current = (no) => {
    copyLink(no);
    say(no ? `Link to turn ${no} copied` : "Link copied");
  };
  const canCopy = Boolean(copyLink);
  const copyTurn = useMemo(
    () => (canCopy ? (no) => copy.current(no) : undefined),
    [canCopy],
  );
  const copyId = {
    id: "id",
    text: `Copy ${one} ID`,
    onClick: () => {
      copyToClipboard(id);
      enqueueSnackbar(`${cap(one)} ID copied`, { variant: "success" });
      say(`${cap(one)} ID copied`);
    },
  };
  // The newest word on the reading: while it loads, what its row knows.
  const word = model ? verdict?.newest : known?.diagnosis?.verdict;
  const readAt = model?.brokeAt ? noOf(model, model.brokeAt) : null;
  const brokeAt = model ? readAt : known?.diagnosis?.broke_turn ?? null;
  return (
    // The letters, the marks and the buttons in it are what one presses;
    // these handlers only look after the focus and the light.
    <Box
      ref={root}
      className="reader"
      data-testid="conversation-reader"
      data-wide={wide ? "" : undefined}
      data-tight={tight ? "" : undefined}
      data-one={model && model.turns.length < 2 ? "" : undefined}
      data-unfounded={model?.unfounded ? "" : undefined}
      data-wrong={isWrong(word) ? "" : undefined}
      data-quiet={isQuiet(word, brokeAt) ? "" : undefined}
      sx={[readerSx, verdictSx]}
      onClick={onClick}
      onMouseOver={onPoint}
      onFocus={onPoint}
    >
      <Bar
        wide={wide}
        walk={walk}
        names={{ prev: nameAt(-1), next: nameAt(1) }}
        onStep={step}
        onList={toggleList}
        listOpen={listOpen}
        topicName={topicName}
        title={title}
        one={one}
        gone={status === "gone"}
        observe={observe}
        copyLink={
          copyTurn &&
          (() => {
            // The turn being read, when it is not the one it opens on.
            const n = kept().reading;
            const moved1 = model && n && n !== model.home;
            copyTurn(moved1 ? noOf(model, n) : null);
          })
        }
        menu={{ actions: moved ? [] : actions, more: [copyId, ...more] }}
        onClose={onClose}
      />
      {status === "gone" && <Gone message={message} one={one} />}
      {status !== "gone" && !model && (
        <Waiting
          known={known}
          one={one}
          labels={labels}
          wide={wide}
          height={root.current?.clientHeight}
          actions={moved ? [] : actions}
          failed={status === "failed"}
          onRetry={onRetry}
          late={first.current !== id}
        />
      )}
      {model && (
        <VerdictProvider model={model} verdict={verdict} root={root} say={say}>
          <Body
            key={`${id}-${wide ? "two" : "one"}`}
            ref={body}
            model={model}
            wide={wide}
            kept={kept()}
            startTurn={startTurn}
            takeFocus={takeFocus}
            actions={actions}
            moved={moved}
            observe={observe}
            copyLink={copyTurn}
            nextName={nameAt(1)}
            onNext={onNext}
            onMoved={passing.current ? undefined : seen}
            say={say}
          />
        </VerdictProvider>
      )}
      {listOpen && walk && (
        <ReaderList
          walk={walk}
          labels={labels}
          one={one}
          opened={opened}
          wide={wide}
          onPick={(to) => {
            setListOpen(false);
            if (to === id) {
              seen();
              body.current?.focusWords();
            } else open(to);
          }}
          onShow={(to) => open(to, { stay: true, pass: true })}
          onClose={closeList}
          register={(go) => {
            mover.current = go;
          }}
        />
      )}
      <div className="sr" aria-live="polite">
        {live}
      </div>
    </Box>
  );
}
ConversationReader.propTypes = {
  id: PropTypes.string.isRequired,
  status: PropTypes.oneOf(["loading", "failed", "gone", "ready"]).isRequired,
  data: PropTypes.object,
  // What people say of its reading (useVerdicts); null where nobody can.
  verdict: PropTypes.object,
  // The server's words for a conversation that is gone.
  message: PropTypes.string,
  known: PropTypes.object,
  one: PropTypes.string,
  labels: PropTypes.object,
  topicName: PropTypes.string,
  // The drawer's own width, until it is measured.
  size: PropTypes.number,
  // The turn a link opens, by its number.
  startTurn: PropTypes.number,
  walk: PropTypes.object,
  opened: PropTypes.instanceOf(Set),
  onOpened: PropTypes.func,
  onOpen: PropTypes.func,
  actions: PropTypes.array.isRequired,
  // What only the menu holds.
  more: PropTypes.array.isRequired,
  moved: PropTypes.object,
  copyLink: PropTypes.func,
  onRetry: PropTypes.func,
  onClose: PropTypes.func.isRequired,
};
