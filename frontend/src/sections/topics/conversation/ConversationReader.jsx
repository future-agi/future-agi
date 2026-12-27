import React, {
  useCallback,
  useEffect,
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
import SideDrawer from "src/components/side-drawer";
import { copyToClipboard } from "src/utils/utils";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import {
  firstTurns,
  readConversation,
  turnsAt,
} from "src/sections/projects/TracesDrawer/reader/conversationModel";
import { ReaderContext } from "src/sections/projects/TracesDrawer/reader/readerContext";
import { Press } from "src/sections/projects/TracesDrawer/reader/ReaderParts";
import { readerSx } from "src/sections/projects/TracesDrawer/reader/readerStyles";
import {
  count,
  grouped,
} from "src/sections/projects/TracesDrawer/reader/readerText";
import ReaderTurn, {
  Run,
} from "src/sections/projects/TracesDrawer/reader/ReaderTurn";
import TurnList, {
  TurnRail,
} from "src/sections/projects/TracesDrawer/reader/TurnList";
import useReaderPlace, {
  light,
} from "src/sections/projects/TracesDrawer/reader/useReaderPlace";
import { cap } from "src/sections/projects/TracesDrawer/reader/words";
import ReadingPlace, {
  useLaid,
  useWelcome,
} from "src/sections/projects/TracesDrawer/ReadingPlace";
import useSessionReading, {
  breakOf,
  knowsBreak,
} from "src/sections/projects/TracesDrawer/useSessionReading";
import useUnitWords from "src/sections/projects/TracesDrawer/useUnitWords";
import WordsGone from "src/sections/projects/TracesDrawer/WordsGone";
import { hostSx } from "./hostStyles";
import { awayWords } from "./useConversationWalk";

// The frame Insights shows a conversation in until the one session screen
// (projects/TracesDrawer) takes its props: a bar, the reading, the turns and
// the words. Everything it is made of is the screen's own; only this frame
// goes. It reads the words by the transcript, of a session too.

const WIDE = 900;
const NARROW_PX = 480;
// Opened counts what was in sight for a second, not what one ran past.
const SEEN_MS = 1000;
const PATIENT_MS = 1500;
const LANGS = { arabic: "ar", chinese: "zh", japanese: "ja", korean: "ko" };
const langOf = (chips) =>
  LANGS[
    String(
      chips?.find((chip) => chip?.key === "language")?.value ?? "",
    ).toLowerCase()
  ];

function useWidth(root, first) {
  const [width, setWidth] = useState(first);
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
  return { wide: width >= WIDE, tight: width < 440 };
}

function Bar({ walk, onStep, onList, listOpen, title, copy, items, onClose }) {
  const [anchor, setAnchor] = useState(null);
  let place = "";
  if (walk && walk.index !== null) {
    place =
      walk.index < 0
        ? awayWords(walk.away)
        : `${grouped(walk.index + 1)} of ${grouped(walk.total)}`;
  }
  const step = (d, id, icon, word) => {
    const name = walk.nameAt?.(d);
    const key = d < 0 ? "K" : "J";
    return (
      <Tooltip
        title={`${d < 0 ? "Previous" : "Next"} (${key})${name ? `: ${name}` : ""}`}
        arrow
      >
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
            onClick={(event) => onStep(d, event.detail === 0)}
          >
            {word}
          </Button>
        </span>
      </Tooltip>
    );
  };
  return (
    <header className="bar">
      {place && (
        <Press
          className="nth"
          aria-expanded={listOpen}
          aria-label={`${place}${walk.which ? ` ${walk.which}` : ""}: show the list`}
          onClick={onList}
        >
          <span>
            {place}
            {walk.index >= 0 && walk.which && (
              <span className="only">{` ${walk.which}`}</span>
            )}
          </span>
          <Iconify icon="solar:alt-arrow-down-linear" width={12} />
        </Press>
      )}
      <span className="topic">{title}</span>
      {copy && (
        <Tooltip title="Copy link" arrow>
          <IconButton size="small" aria-label="Copy link" onClick={copy}>
            <Iconify icon="solar:link-linear" width={16} />
          </IconButton>
        </Tooltip>
      )}
      <IconButton
        size="small"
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
      {walk && step(-1, walk.prevId, "solar:alt-arrow-up-linear", "Prev")}
      {walk && step(1, walk.nextId, "solar:alt-arrow-down-linear", "Next")}
      <Tooltip title="Close (Esc)" arrow>
        <IconButton size="small" aria-label="Close" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Tooltip>
    </header>
  );
}
Bar.propTypes = {
  walk: PropTypes.object,
  onStep: PropTypes.func,
  onList: PropTypes.func,
  listOpen: PropTypes.bool,
  title: PropTypes.string,
  copy: PropTypes.func,
  items: PropTypes.array,
  onClose: PropTypes.func,
};

const Actions = ({ actions }) => (
  <div className="actions">
    {actions.map((action) => (
      <Tooltip
        key={action.id}
        title={action.busy ? "" : action.tip || ""}
        arrow
        describeChild
      >
        <Button
          variant="outlined"
          color="inherit"
          size="medium"
          disabled={action.busy}
          onClick={action.onClick}
        >
          {action.text}
        </Button>
      </Tooltip>
    ))}
  </div>
);
Actions.propTypes = { actions: PropTypes.array.isRequired };

const Grey = ({ width, height = 12, under = 10 }) => (
  <Box
    component="i"
    className="sk"
    sx={{ width, height, mb: `${under}px`, maxWidth: "100%" }}
  />
);
Grey.propTypes = {
  width: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  height: PropTypes.number,
  under: PropTypes.number,
};
const Waiting = ({ one }) => (
  <div
    className="col late1"
    role="status"
    aria-busy="true"
    aria-label={`Loading the ${one}`}
  >
    <Grey width={150} height={10} under={16} />
    <Box sx={{ display: "flex", justifyContent: "flex-end" }}>
      <Grey width={260} height={38} under={18} />
    </Box>
    {["100%", "96%", "99%", "91%", "38%"].map((width) => (
      <Grey key={width} width={width} />
    ))}
  </div>
);
Waiting.propTypes = { one: PropTypes.string };

const setOf = (list) => new Set(list);

/** One open conversation: everything but the bar. */
function Body({
  root,
  id,
  one,
  words,
  session,
  topic,
  known,
  wide,
  kept,
  startTrace,
  startTurn,
  actions,
  removal,
  labels,
  projectId,
  awaitsReading,
  copyLink,
  onOpenTrace,
  say,
  register,
}) {
  const { exchanges, status, loaded, total } = words;
  const ready = status === "ready";
  const can = useCanStartRuns();
  const was = useRef(null);
  const model = useMemo(() => {
    was.current = readConversation(exchanges, { total, was: was.current });
    return was.current;
  }, [exchanges, total]);
  // Opened by a link its row may not be known yet.
  const fromTopic = Boolean(known || topic?.id);

  // What the reading says of the words is there with them, or it comes later
  // and moves none of them.
  const column = useRef(null);
  const wordsDrawn = useRef(false);
  const reading = useWelcome({
    id,
    reading: session.reading,
    column,
    late: wide && !fromTopic && wordsDrawn.current,
  });
  const place = useRef(null);
  const { over, soft, meet, lay } = useLaid({
    id,
    drawn: wordsDrawn.current,
    inSight: () => place.current?.inSight() ?? [],
    keep: (change) => place.current?.keep(change),
  });

  // Where it opens: at the turn a link names, from a topic at the one that
  // broke, else at its beginning. What draws the reading may be a moment
  // behind the words; they do not wait for it longer than this.
  const [patient, setPatient] = useState(true);
  useEffect(() => {
    if (!ready) return undefined;
    const timer = setTimeout(() => setPatient(false), PATIENT_MS);
    return () => clearTimeout(timer);
  }, [ready]);
  const waits =
    fromTopic &&
    patient &&
    !knowsBreak({ exchanges, over, waiting: session.waiting }) &&
    Boolean(reading || session.waiting);
  const home = useMemo(() => {
    if (kept.home !== undefined) return kept.home;
    if (!ready || waits) return null;
    const linked = startTrace
      ? exchanges.find((item) => item.traceId === startTrace)
      : exchanges.find((item) => item.index + 1 === startTurn);
    if (linked) return linked.index + 1;
    const broke = fromTopic
      ? breakOf({ exchanges, reading: session.reading, over })
      : null;
    return broke === null ? null : broke + 1;
    // Where it opened stays, whatever is laid over the words later.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready, waits, exchanges]);
  const opens = ready && !waits;
  if (opens && kept.home === undefined) kept.home = home;
  // Only words that are on the screen can be moved by what is laid over them.
  useEffect(() => {
    wordsDrawn.current = opens;
  });

  const [shown, setShown] = useState(() => kept.shown ?? null);
  const [open, setOpen] = useState(() => kept.open ?? null);
  const [callsOpen, setCallsOpen] = useState(() => new Set());
  const inPage = useMemo(
    () => shown ?? setOf(firstTurns(model.turns, kept.home ?? null, wide)),
    [shown, model.turns, kept.home, wide],
  );
  const isOpen = (n) => {
    if (open) return open.has(n);
    return (kept.home ?? null) === null || n === kept.home;
  };
  const all = () => model.turns.map((turn) => turn.n);
  const setOpenOf = (n, next) =>
    setOpen((old) => {
      const now = new Set(old ?? all().filter(isOpen));
      if (next) now.add(n);
      else now.delete(n);
      return now;
    });
  const openTurn = (n) => {
    setOpenOf(n, true);
    meet(n - 1);
  };
  kept.shown = shown;
  kept.open = open;

  const [told, setTold] = useState(false);
  const [figure, setFigure] = useState(null);
  const [choosing, setChoosing] = useState(false);
  const choose = useRef(null);
  const registerChoice = useCallback((take) => {
    choose.current = take;
  }, []);
  const move = useReaderPlace({
    root,
    wide,
    turns: model.turns,
    shown: inPage,
    setShown: (change) =>
      setShown((old) =>
        typeof change === "function" ? change(old ?? inPage) : change,
      ),
    home: kept.home ?? null,
    over,
    openTurn,
    ready: opens,
    kept,
    say,
    onTell: setTold,
  });
  place.current = move;
  const newest = useRef(null);
  newest.current = move;
  const act = useMemo(
    () => ({
      go: (index, at, options) => newest.current.go(index, at, options),
      toWords: (v, options) => {
        setTold(false);
        newest.current.toWords(v, options);
      },
      toClaim: (v, el, options) => newest.current.toClaim(v, el, options),
    }),
    [],
  );
  const context = useMemo(
    () => ({
      model,
      wide,
      lang: langOf(session.reading?.chips),
      rows: move.rows,
      kept: kept.views,
      act,
    }),
    [model, wide, session.reading, move.rows, kept.views, act],
  );
  useEffect(() => {
    register({
      escape: () => {
        if (choosing) {
          setChoosing(false);
          return true;
        }
        if (!told) return false;
        setTold(false);
        newest.current.comeBack();
        return true;
      },
    });
    return () => register(null);
  }, [register, told, choosing]);

  // The words take the focus once they are there: then Space, Page Down, Home
  // and End move them with no code of ours. Whoever judges stays in the reading.
  useEffect(() => {
    if (!opens) return;
    if (document.activeElement?.closest?.(".claimed, .bar, .list")) return;
    newest.current.focusWords();
  }, [opens]);

  const everyOpen = all().every(isOpen);
  const toggleAll = () =>
    move.keep(() => {
      setOpen(setOf(everyOpen ? [kept.home].filter(Boolean) : all()));
      setShown(
        setOf(turnsAt(model.turns, kept.home ?? null, move.reading + 1)),
      );
    });
  const listed = exchanges.length > 1 || (total ?? 0) > 1;
  const allButton = listed && (
    <Press className="text" onClick={toggleAll}>
      {everyOpen ? "Fold replies" : "Show replies"}
    </Press>
  );
  const listProps = {
    exchanges,
    loaded,
    total,
    reading: move.reading,
    over,
    onGo: (index, options) => {
      openTurn(index + 1);
      move.go(index, undefined, options);
    },
    onLoad: words.loadAt,
    onChoose: choosing ? (index) => choose.current?.(index) : null,
  };

  const rows = [];
  const first = !wide && model.turns[0];
  model.turns.forEach((turn, k) => {
    if (inPage.has(turn.n)) {
      rows.push(
        <ReaderTurn
          key={`${turn.exchange.traceId}:${turn.index}`}
          exchange={turn.exchange}
          open={isOpen(turn.n)}
          over={over?.turns.get(turn.index) ?? null}
          soft={Boolean(soft?.has(turn.index))}
          home={turn.n === kept.home}
          prior={turn.n === (kept.home ?? 0) - 1}
          current={turn.index === move.reading}
          callsOpen={callsOpen.has(turn.index)}
          onOpen={(next) =>
            next
              ? openTurn(turn.n)
              : move.keep(() => setOpenOf(turn.n, false), `#turn-${turn.n}`)
          }
          onCalls={(next) =>
            setCallsOpen((old) => {
              const now = new Set(old);
              if (next) now.add(turn.index);
              else now.delete(turn.index);
              return now;
            })
          }
          onOpenTrace={() => onOpenTrace(turn.exchange.traceId)}
          onCopyLink={
            copyLink ? () => copyLink(turn.exchange.traceId, turn.n) : undefined
          }
        />,
      );
      return;
    }
    if (k > 0 && !inPage.has(model.turns[k - 1].n)) return;
    let last = k;
    while (
      last + 1 < model.turns.length &&
      !inPage.has(model.turns[last + 1].n)
    )
      last += 1;
    const until = model.turns[last].n;
    let where = "between";
    if (until < (kept.home ?? 0)) where = "before";
    else if (last === model.turns.length - 1) where = "after";
    rows.push(
      <Run
        key={`run-${where}-${String(rows.length)}`}
        from={turn.n}
        to={until}
        place={where}
        first={first && !k ? first.says.slice(0, 120) : ""}
        over={over}
        onShow={(a, b) =>
          move.keep(() =>
            setShown((old) => {
              const now = new Set(old ?? inPage);
              for (let n = a; n <= b; n += 1) now.add(n);
              return now;
            }),
          )
        }
      />,
    );
  });

  const barred = !wide && opens && kept.home === null;
  return (
    <ReaderContext.Provider value={context}>
      <div className="sheet" tabIndex={wide ? undefined : -1}>
        <section
          className="claim"
          ref={column}
          aria-label={`About this ${one}`}
        >
          <div className="read">
            <ReadingPlace
              projectId={projectId}
              reading={reading}
              at={session.at}
              waiting={session.waiting || Boolean(session.reading && !reading)}
              held={awaitsReading || fromTopic}
              exchanges={exchanges}
              total={total}
              barred={barred}
              told={told}
              onTold={setTold}
              one={one}
              labels={labels}
              can={can}
              removal={removal}
              choosing={choosing}
              onChoosing={setChoosing}
              register={registerChoice}
              onOver={lay}
              onOpenTrace={onOpenTrace}
              say={say}
            />
            {wide && listed && ready && (
              <TurnList
                {...listProps}
                figure={figure}
                onFigure={setFigure}
                found={null}
              />
            )}
          </div>
          {wide && actions.length > 0 && (
            <div className="ways">
              <Actions actions={actions} />
            </div>
          )}
        </section>
        <div className="main">
          <div className="over">
            <span className="head1">Conversation</span>
            {wide && allButton}
          </div>
          <div
            className="talk"
            role="region"
            aria-label={`The ${one}${exchanges.length ? `, ${count(model.of, "turn")}` : ""}`}
            tabIndex={wide ? -1 : undefined}
          >
            {!wide && listed && ready && (
              <TurnRail {...listProps}>{allButton}</TurnRail>
            )}
            {/* Until the reading of a topic's conversation is laid over the
                words nobody knows where it opens. */}
            {(status === "waiting" || (ready && !opens)) && (
              <Waiting one={one} />
            )}
            {status === "failed" && (
              <div className="col">
                <div className="gone" role="alert">
                  <p className="lead">{`Couldn't load this ${one}`}</p>
                  <Button
                    variant="outlined"
                    color="inherit"
                    size="medium"
                    onClick={words.retry}
                  >
                    Retry
                  </Button>
                </div>
              </div>
            )}
            {status === "missing" && (
              <div className="col">
                <div className="gone" role="alert">
                  <p className="lead">{`${cap(one)} not found`}</p>
                  <p>{`This ${one} is no longer available.`}</p>
                </div>
              </div>
            )}
            {opens && (
              <div className="col">
                {exchanges.length ? (
                  rows
                ) : (
                  <WordsGone
                    gone={words.gone ?? undefined}
                    reading={reading}
                    one={one}
                  />
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </ReaderContext.Provider>
  );
}
Body.propTypes = {
  root: PropTypes.object.isRequired,
  id: PropTypes.string.isRequired,
  one: PropTypes.string,
  words: PropTypes.object.isRequired,
  session: PropTypes.object.isRequired,
  topic: PropTypes.object,
  known: PropTypes.object,
  wide: PropTypes.bool,
  kept: PropTypes.object.isRequired,
  startTrace: PropTypes.string,
  startTurn: PropTypes.number,
  actions: PropTypes.array.isRequired,
  removal: PropTypes.object,
  labels: PropTypes.object,
  projectId: PropTypes.string,
  awaitsReading: PropTypes.bool,
  copyLink: PropTypes.func,
  onOpenTrace: PropTypes.func,
  say: PropTypes.func,
  register: PropTypes.func,
};

const typing = (el) =>
  /^(INPUT|TEXTAREA|SELECT)$/.test(el?.tagName) || el?.isContentEditable;
const WORD = { session: "session", run: "run", call: "call" };

/** What is in the drawer: it is made with it, so its element is there from the
 * start. */
function Frame({
  onClose,
  projectId,
  unit = "session",
  rowData,
  at = null,
  topic = null,
  known = null,
  labels,
  awaitsReading = false,
  walk = null,
  actions = [],
  more = [],
  removal = null,
  copyLink,
  onSeen,
  width = "wide",
}) {
  const navigate = useNavigate();
  const id = String(rowData.session_id);
  const one = WORD[unit];
  const root = useRef(null);
  const { wide, tight } = useWidth(root, width === "narrow" ? NARROW_PX : 1100);
  const lens = topic?.lens;
  const { words, reading: whole } = useUnitWords(id, {
    projectId,
    lens,
    userId: known?.user_id,
  });
  const alone = useSessionReading({
    projectId,
    id,
    lens,
    after: words.status === "ready",
    known,
    topic,
  });
  const session = unit === "session" ? alone : whole;
  const [live, setLive] = useState("");
  const say = useCallback(
    (text) => setLive((was) => (was === text ? `${text}\u00a0` : text)),
    [],
  );
  const places = useRef(new Map());
  const keptOf = () => {
    const key = `${id}-${wide}`;
    if (!places.current.has(key)) {
      places.current.set(key, { views: new Map() });
    }
    return places.current.get(key);
  };
  const [listOpen, setListOpen] = useState(false);
  const mover = useRef(null);
  const from = useRef(null);
  const body = useRef(null);
  const registerBody = useCallback((it) => {
    body.current = it;
  }, []);
  const registerMove = useCallback((it) => {
    mover.current = it;
  }, []);

  const passing = useRef(false);
  const ready = words.status === "ready";
  const seen = useRef(onSeen);
  seen.current = onSeen;
  useEffect(() => {
    if (!ready || passing.current) return undefined;
    const timer = setTimeout(() => seen.current?.(id), SEEN_MS);
    return () => clearTimeout(timer);
  }, [ready, id, listOpen]);
  const go = (to, pass = false) => {
    passing.current = pass;
    if (to) walk.onOpen(to);
  };
  const step = (d, stay) => {
    if (!walk) return;
    if (listOpen) {
      mover.current?.(d);
      return;
    }
    go(d > 0 ? walk.nextId : walk.prevId);
    if (!stay && document.activeElement?.closest?.(".bar")) {
      root.current?.querySelector(".talk")?.focus({ preventScroll: true });
    }
  };
  const closeList = ({ back = false, undo = false } = {}) => {
    setListOpen(false);
    passing.current = false;
    if (undo && from.current !== id) go(from.current);
    if (back) root.current?.querySelector(".nth")?.focus();
  };
  const onKeyDown = (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey || typing(event.target))
      return;
    const key = event.key.toLowerCase();
    if (key === "escape") {
      if (listOpen) closeList({ back: true, undo: true });
      else if (!body.current?.escape()) return;
    } else if (walk && (key === "j" || key === "k")) step(key === "j" ? 1 : -1);
    else return;
    event.preventDefault();
    event.stopPropagation();
  };
  const onPoint = (event) => {
    const item = event.target.closest?.("[data-v]");
    light(root.current, item ? item.dataset.v : null);
  };
  const { List } = walk ?? {};
  const items = [
    ...(wide ? [] : actions),
    ...(!wide && actions.length ? [null] : []),
    {
      id: "id",
      text: `Copy ${one} ID`,
      onClick: () => {
        copyToClipboard(id);
        enqueueSnackbar(`${cap(one)} ID copied`, { variant: "success" });
      },
    },
    ...more,
  ];
  return (
    // The letters, the marks and the buttons in it are what one presses; these
    // handlers only look after the light and the keys.
    <Box
      ref={root}
      className="reader"
      data-testid="conversation-reader"
      data-wide={wide ? "" : undefined}
      data-tight={tight ? "" : undefined}
      sx={[readerSx, hostSx]}
      onKeyDown={onKeyDown}
      onMouseOver={onPoint}
      onFocus={onPoint}
    >
      <Bar
        walk={walk}
        onStep={step}
        onList={() => {
          if (listOpen) {
            closeList({ back: true });
            return;
          }
          from.current = id;
          setListOpen(true);
        }}
        listOpen={listOpen}
        title={topic?.name}
        copy={copyLink && (() => copyLink(null))}
        items={items}
        onClose={onClose}
      />
      <Body
        key={`${id}-${wide ? "two" : "one"}`}
        root={root}
        id={id}
        one={one}
        words={words}
        session={session}
        topic={topic}
        known={known}
        wide={wide}
        kept={keptOf()}
        startTrace={at?.traceId}
        startTurn={at?.turn}
        actions={actions}
        removal={removal}
        labels={labels}
        projectId={projectId}
        awaitsReading={awaitsReading}
        copyLink={copyLink}
        onOpenTrace={(traceId) =>
          navigate(`/dashboard/observe/${projectId}/trace/${traceId}`)
        }
        say={say}
        register={registerBody}
      />
      {listOpen && List && (
        <List
          wide={wide}
          onPick={(to) => {
            closeList();
            if (to !== id) go(to);
          }}
          onShow={(to) => go(to, true)}
          onClose={closeList}
          register={registerMove}
        />
      )}
      <div className="sr" aria-live="polite">
        {live}
      </div>
    </Box>
  );
}
Frame.propTypes = {
  onClose: PropTypes.func.isRequired,
  projectId: PropTypes.string.isRequired,
  unit: PropTypes.oneOf(["session", "run", "call"]),
  rowData: PropTypes.object.isRequired,
  at: PropTypes.object,
  topic: PropTypes.object,
  known: PropTypes.object,
  labels: PropTypes.object,
  awaitsReading: PropTypes.bool,
  walk: PropTypes.object,
  actions: PropTypes.array,
  more: PropTypes.array,
  removal: PropTypes.object,
  copyLink: PropTypes.func,
  onSeen: PropTypes.func,
  width: PropTypes.oneOf(["wide", "narrow", "page"]),
};

/** The drawer. Its props are the session screen's (SessionScreenProps). */
export default function ConversationReader({ open = true, ...props }) {
  const { onClose, width } = props;
  return (
    <SideDrawer
      open={open}
      onClose={onClose}
      size="lg"
      disableRestoreFocus
      PaperProps={{
        "aria-labelledby": "session-reading",
        "aria-describedby": "session-reading-why session-reading-state",
        sx: {
          p: 0,
          width: width === "narrow" ? NARROW_PX : "clamp(960px, 72vw, 1400px)",
        },
      }}
    >
      <Frame {...props} />
    </SideDrawer>
  );
}
ConversationReader.propTypes = {
  ...Frame.propTypes,
  open: PropTypes.bool,
};
