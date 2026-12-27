import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { Box, Button, Tooltip } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import { runTopicEdit } from "src/sections/topics/explore/topic/topicEdits";
import { liveTopicHref } from "src/sections/topics/explore/live/liveModel";
import {
  requestTopic,
  useTopicLookupStore,
} from "src/sections/topics/explore/observe/observeTopicColumn";
import { useTopicsReadable } from "src/sections/topics/explore/observe/useTopicsReadable";
import { topicLens } from "src/sections/topics/explore/topicsFromInsights";
import { useReader } from "../reader/readerContext";
import { inShort, Press, Square, Ticks } from "../reader/ReaderParts";
import { tidy } from "../reader/readerText";
import { cap, WHO } from "../reader/words";
import { useSessionEvals } from "../SessionEvalsList";
import {
  endingsOf,
  evalsRow,
  isEchoed,
  misfits,
  sessionResults,
  spotsOf,
} from "./claimModel";
import { readingOver } from "./readingModel";
import { claimSx, stuckSx } from "./readingStyles";
import { wantedOf } from "./readingWords";
import useVerdicts from "./useVerdicts";
import {
  isPlaced,
  isWrong,
  placed,
  pressed,
  RIGHT,
  WRONG,
} from "./verdictModel";
import { everyWord, stateParts, stateWords } from "./verdictWords";

// What the AI's reading of a conversation says: what broke, in a few words and
// in a sentence, where, whether that is so, what does not fit, what the user
// wanted and how it ended. It is the first part of the left column, and in one
// column also a line under the bar that opens in place. It is loaded with the
// first reading only, lays it over the words (`onOver`), and holds what people
// say of it.

const ANSWERS = [
  [RIGHT, "R", "solar:check-linear"],
  [WRONG, "W", "solar:close-linear"],
];

// ---- The sentence, and where it stands ----

// A name or number of the sentence as the way to its place in the
// conversation; hover and focus light both ends, the tooltip says where it is.
function Door({ door, words }) {
  const { act } = useReader();
  const where = `${door.quote ? `Quote ${door.quote}, ` : ""}${door.role ? `${WHO[door.role]}, ` : ""}turn ${door.index + 1}`;
  return (
    <Tooltip title={cap(where)} arrow describeChild>
      <Press
        className="door"
        data-v={door.turn ? undefined : door.id}
        data-to="words"
        onClick={(event) => {
          if (door.turn) act.go(door.index, "reply");
          else act.toWords(door.id, { mouse: event.detail > 0 });
        }}
      >
        <Ticks text={words} />
      </Press>
    </Tooltip>
  );
}
Door.propTypes = {
  door: PropTypes.object.isRequired,
  words: PropTypes.string.isRequired,
};

const NEAR = 48;
// The names and numbers of the sentence that stand in the conversation, each a
// way there. A comma or a bracket beside one stays on its line.
function Sentence({ over, id }) {
  const { why: text, doors } = over;
  if (!text) return null;
  const out = [];
  let done = 0;
  doors.forEach((door) => {
    const [, lead] = /(\S*)$/.exec(text.slice(done, door.from));
    const [tail] = /^\S*/.exec(text.slice(door.to));
    out.push(
      <Ticks
        key={`t${done}`}
        text={text.slice(done, door.from - lead.length)}
      />,
    );
    const next = doors.find((one) => one.from > door.from)?.from ?? Infinity;
    const end = Math.min(door.to + tail.length, next);
    done = lead.length + end - door.from > NEAR ? door.to : end;
    out.push(
      <span className="glue" key={door.from}>
        {lead}
        <Door door={door} words={text.slice(door.from, door.to)} />
        {text.slice(door.to, done)}
      </span>,
    );
  });
  return (
    <p className="why" dir="auto" id={id}>
      {out}
      <Ticks text={text.slice(done)} />
    </p>
  );
}
Sentence.propTypes = {
  over: PropTypes.object.isRequired,
  id: PropTypes.string,
};

function Letter({ quote }) {
  const { act } = useReader();
  const { n, text, red, at } = quote;
  const where = `${WHO[at.role]}, turn ${at.index + 1}${red ? ", where it broke" : ""}`;
  return (
    <Tooltip title={inShort(text)} arrow>
      <Press
        className="fn"
        data-v={n}
        data-to="words"
        aria-label={`Quote ${n}, ${where}: ${tidy(text)}`}
        onClick={(event) => act.toWords(n, { mouse: event.detail > 0 })}
      >
        <Square n={n} red={red} />
      </Press>
    </Tooltip>
  );
}
Letter.propTypes = { quote: PropTypes.object.isRequired };

const Letters = ({ quotes }) => (
  <span className="nums">
    {quotes.map((quote) => (
      <Letter key={quote.n} quote={quote} />
    ))}
  </span>
);
Letters.propTypes = { quotes: PropTypes.array.isRequired };

// The turn that broke, as a way there, and the letters of its quotes; those of
// other turns behind their own.
function Spots({ over, lone, by, one }) {
  const { act } = useReader();
  const { broke, own, others } = spotsOf(over);
  if (broke === null && !others.length) return null;
  // As above the reply itself: red only where something there bears it out.
  const isRed = Boolean(over.turns.get(over.brokeAt)?.here?.red);
  return (
    <p className="spot">
      {broke !== null &&
        (lone ? (
          "Broke here"
        ) : (
          <Press
            className={isRed ? "ref red" : "ref"}
            onClick={() => act.go(broke - 1, "reply")}
          >
            {`Broke in turn ${broke}${by ? `, by ${by}` : ""}`}
          </Press>
        ))}
      {own.length > 0 && <Letters quotes={own} />}
      {others.map(({ n, quotes }, k) => (
        <span className="sp2" key={n}>
          {!k && (broke === null ? "Quoted in " : "also ")}
          {lone ? `this ${one}` : `turn ${n}`}
          <Letters quotes={quotes} />
        </span>
      ))}
    </p>
  );
}
Spots.propTypes = {
  over: PropTypes.object.isRequired,
  lone: PropTypes.bool,
  // The person who named that turn.
  by: PropTypes.string,
  one: PropTypes.string,
};

// ---- Whether it is so ----

// After "Wrong" one press more says what is right, asked where the answer was
// given and nowhere in the words. Nobody has to. "Another turn" makes the list
// below the place to choose from.
function WhatIsRight({ choosing, turns, wide, onChoosing, onPlace, same }) {
  if (choosing) {
    return (
      <div className="where" role="group" aria-label="Where did it break?">
        <p role="status">
          {`Which turn? Choose it ${wide ? "in the list below" : "in the row of turns"}.`}
        </p>
        <Press className="text" onClick={() => onChoosing(false)}>
          Cancel
        </Press>
      </div>
    );
  }
  const put = (text, onClick) => (
    <Button variant="outlined" color="inherit" size="small" onClick={onClick}>
      {text}
    </Button>
  );
  return (
    <div className="where" role="group" aria-label="What is right?">
      <p>What is right?</p>
      <div className="answers">
        {put("Nothing broke", () => onPlace({ nothing_broke: true }))}
        {turns > 1 && put("Another turn", () => onChoosing(true))}
        {same !== null && put("Other reason", () => onPlace({ turn: same }))}
      </div>
    </div>
  );
}
WhatIsRight.propTypes = {
  choosing: PropTypes.bool,
  turns: PropTypes.number.isRequired,
  wide: PropTypes.bool,
  onChoosing: PropTypes.func.isRequired,
  onPlace: PropTypes.func.isRequired,
  // The number of the turn the reading names, for the same place with another
  // reason.
  same: PropTypes.number,
};

function Review({ id, list, broke, numberOf, mine, can, onAnswer }) {
  const newest = list[0] ?? null;
  const [who, rest] = stateParts(newest, broke, numberOf);
  const others = list.length - 1;
  return (
    <div className="review">
      <Tooltip
        arrow
        describeChild
        title={
          newest
            ? everyWord(list, broke, numberOf).map((line) => (
                <div key={line}>{line}</div>
              ))
            : ""
        }
      >
        {/* Who else answered, and when, is written nowhere else, so the
            keyboard reaches it. */}
        <p
          className={`state${isWrong(newest) ? " wrong" : ""}`}
          id={id}
          tabIndex={newest ? 0 : undefined}
        >
          {(who || isWrong(newest)) && <span className="sr">AI reading. </span>}
          {who && <bdi>{who}</bdi>}
          <span>{rest}</span>
          {others > 0 && (
            <span>
              <span aria-hidden="true">{` +${others}`}</span>
              <span className="sr">{` ${others} more answered.`}</span>
            </span>
          )}
        </p>
      </Tooltip>
      {can && (
        <div
          className="judge"
          role="group"
          aria-label="Is the AI's reading right?"
        >
          {ANSWERS.map(([word, key, icon]) => {
            const on = mine?.verdict === word.verdict;
            return (
              <Tooltip
                key={word.verdict}
                arrow
                describeChild
                title={
                  on
                    ? "Take your answer back"
                    : `The AI's reading is ${word.verdict} (${key} while you are in the reading)`
                }
              >
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  data-judge={word.verdict}
                  aria-pressed={on}
                  aria-keyshortcuts={key}
                  startIcon={<Iconify icon={icon} width={12} />}
                  onClick={() => onAnswer(word)}
                >
                  {cap(word.verdict)}
                </Button>
              </Tooltip>
            );
          })}
        </div>
      )}
    </div>
  );
}
Review.propTypes = {
  id: PropTypes.string,
  list: PropTypes.array.isRequired,
  broke: PropTypes.number,
  numberOf: PropTypes.func.isRequired,
  mine: PropTypes.object,
  can: PropTypes.bool,
  onAnswer: PropTypes.func.isRequired,
};

// ---- What does not fit, and the rows ----

function Audit({ items, onLoadAll, onOpenTrace }) {
  const { act } = useReader();
  if (!items.length) return null;
  return (
    <ul className="audit">
      {items.map((item) => (
        <li key={item.text}>
          <Iconify icon="solar:danger-circle-linear" width={14} />
          <span>
            {item.text}
            {item.to && (
              <Press
                className="ref"
                onClick={() => act.go(item.to.index, item.to.at)}
              >
                <bdi>{item.to.text}</bdi>
              </Press>
            )}
            {item.rest}
            {item.quote && <bdi>{`“${item.quote}”`}</bdi>}
            {item.load && onLoadAll && (
              <>
                {" "}
                <Press className="ref" onClick={onLoadAll}>
                  Load all
                </Press>
              </>
            )}
            {item.trace && onOpenTrace && (
              <>
                {" "}
                <Press className="ref" onClick={() => onOpenTrace(item.trace)}>
                  Open trace
                </Press>
              </>
            )}
          </span>
        </li>
      ))}
    </ul>
  );
}
Audit.propTypes = {
  items: PropTypes.array.isRequired,
  onLoadAll: PropTypes.func,
  onOpenTrace: PropTypes.func,
};

const Row = ({ label, children }) => (
  <div className="row">
    <dt>{label}</dt> <dd dir="auto">{children}</dd>
  </div>
);
Row.propTypes = { label: PropTypes.string, children: PropTypes.node };

// How it ended and how the user took it, in a word or in the whole sentence:
// one thought, one row. The button stays with the last word.
function Ending({ endings, inFull }) {
  const [full, setFull] = useState(inFull);
  const row = (full && endings.more) || endings.row;
  if (!row) return null;
  const more = !inFull && endings.more && row.user;
  const [, most, last] = /^([\s\S]*?)(\S*)$/.exec(row.user ?? "");
  return (
    <Row label={row.label}>
      {row.even ? (
        <strong>{`${row.outcome}, even though it broke.`}</strong>
      ) : (
        row.outcome && `${row.outcome}.`
      )}
      {row.outcome && row.user && " "}
      {more ? (
        <>
          {most}
          <span className="glue">
            {`${last} `}
            <Press
              className="ref"
              aria-expanded={full}
              aria-label={`${full ? "Less" : "More"} on how the user took it`}
              onClick={() => setFull((was) => !was)}
            >
              {full ? "Less" : "More"}
            </Press>
          </span>
        </>
      ) : (
        row.user
      )}
    </Row>
  );
}
Ending.propTypes = {
  endings: PropTypes.object.isRequired,
  inFull: PropTypes.bool,
};

/** Every topic the conversation stands in, one in each grouping of the project:
 * `{others, groupingOf(lens)}`, `others` without the one of `own`. Observe's
 * list may have read them already; else they are asked for once. */
function useTopicsOf({ projectId, unitId, own }) {
  const entries = useTopicLookupStore(
    (state) => state.entries[`${projectId}:${unitId}`],
  );
  useEffect(() => {
    requestTopic(projectId, unitId);
  }, [projectId, unitId]);
  // The groupings have the names this project gave them. Nothing is asked for
  // here, but a refresh of the settings may read them with what this one says:
  // it is the same read as everywhere else.
  const { config } = useTopicsReadable(projectId, { enabled: false });
  return {
    others: (entries ?? []).filter(
      (entry) => entry?.topic_id && entry.lens !== own,
    ),
    groupingOf: (lens) =>
      config?.lenses?.find((item) => item?.id === lens)?.name ||
      topicLens(lens)?.name ||
      "",
  };
}

function TopicLink({ projectId, topic, grouping }) {
  return (
    <>
      <Tooltip title="Open the topic" arrow describeChild>
        <RouterLink
          className="ref"
          to={liveTopicHref(projectId, topic.lens, topic.id)}
        >
          {topic.name}
        </RouterLink>
      </Tooltip>
      {grouping && <span className="grouping">{` (${grouping})`}</span>}
    </>
  );
}
TopicLink.propTypes = {
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  grouping: PropTypes.string,
};

// The topic of the grouping one came from, and the way out of it at its name,
// in Observe as in Insights; then those of the other groupings, which stay.
function TopicRows({
  projectId,
  unitId,
  topic,
  lens,
  one,
  can,
  wrong,
  removal,
  onRemove,
  busy,
}) {
  const { others, groupingOf } = useTopicsOf({
    projectId,
    unitId,
    own: topic?.lens ?? lens,
  });
  const grouping = topic ? groupingOf(topic.lens) : "";
  const rest = others.length > 0 && (
    <Row label={topic || removal.movedFrom ? "Also in" : "Topic"}>
      {others.map((entry, k) => (
        <React.Fragment key={entry.lens}>
          {k > 0 && ", "}
          <TopicLink
            projectId={projectId}
            topic={{ id: entry.topic_id, name: entry.name, lens: entry.lens }}
            grouping={groupingOf(entry.lens)}
          />
        </React.Fragment>
      ))}
    </Row>
  );
  if (removal.movedFrom) {
    return (
      <>
        <Row label="Topic">
          <span role="status">{`Moved out of ${removal.movedFrom}. `}</span>
          {removal.onUndo && (
            <Press className="ref" onClick={removal.onUndo}>
              Undo
            </Press>
          )}
        </Row>
        {rest}
      </>
    );
  }
  if (!topic) return rest || null;
  const from = `${topic.name}${grouping ? ` (${grouping})` : ""}`;
  return (
    <>
      <Row label="Topic">
        <TopicLink projectId={projectId} topic={topic} grouping={grouping} />
        {can && (
          <Tooltip
            title={`Moves this ${one} out of ${from}. ${others.length ? "Its other topics and the reading stay." : "The reading itself stays."}`}
            arrow
            describeChild
          >
            <Press
              className="text rm"
              aria-label={`Remove from ${topic.name}`}
              disabled={busy}
              onClick={onRemove}
            >
              Remove
            </Press>
          </Tooltip>
        )}
        {wrong && (
          <span className="still">
            Still counted there until it is removed.
          </span>
        )}
      </Row>
      {rest}
    </>
  );
}
TopicRows.propTypes = {
  projectId: PropTypes.string.isRequired,
  unitId: PropTypes.string.isRequired,
  topic: PropTypes.object,
  // The grouping the reading was asked for in, also where it has no topic.
  lens: PropTypes.string,
  one: PropTypes.string,
  can: PropTypes.bool,
  wrong: PropTypes.bool,
  removal: PropTypes.object.isRequired,
  onRemove: PropTypes.func.isRequired,
  busy: PropTypes.bool,
};

// Where the opener does not look after the removal itself, as in Observe, the
// reading's own topic is what it is moved out of. The screen remembers it for
// as long as it is open.
function useRemoval({ projectId, reading, given }) {
  const client = useQueryClient();
  const [moved, setMoved] = useState(() => new Map());
  const [busy, setBusy] = useState(false);
  const { topic, unitId: id } = reading;
  const mine = moved.get(id) ?? null;
  const own = {
    movedFrom: mine?.from ?? null,
    onUndo: mine?.undo ?? null,
    run: () =>
      runTopicEdit({
        client,
        projectId,
        lens: topic.lens,
        body: { op: "move_session", unit_ids: [id] },
        message: `Moved out of ${topic.name}. Topics learns from this.`,
        onDone: () =>
          setMoved((was) =>
            new Map(was).set(id, { from: topic.name, undo: null }),
          ),
        onUndone: () =>
          setMoved((was) => {
            const next = new Map(was);
            next.delete(id);
            return next;
          }),
      }),
  };
  const removal = given ?? own;
  const remove = async () => {
    if (busy) return;
    setBusy(true);
    try {
      await removal.run(id);
    } finally {
      setBusy(false);
    }
  };
  return { removal, remove, busy };
}

// ---- The claim ----

const typing = (el) =>
  /^(INPUT|TEXTAREA|SELECT)$/.test(el?.tagName) || el?.isContentEditable;

/**
 * The reading of the open conversation. `reading` and `at` as
 * useSessionReading gives them, `exchanges`, `total` and `calls` (by trace) the
 * words it is laid over, which `onOver` is given back as ReadingOver, null
 * once there is no reading. `barred`: in one column it is a line under the bar
 * from the start, for the conversation opened at its beginning. `told`: it is
 * open over the words there. `choosing`: a turn is being chosen in the list;
 * `register` is given the function that takes the chosen one.
 */
export default function SessionReading({
  projectId,
  reading: given,
  at,
  exchanges,
  total,
  calls = null,
  evalsUnread = false,
  wide,
  barred = false,
  told = false,
  onTold,
  hidden = false,
  one = "session",
  labels,
  can = false,
  removal: ways = null,
  choosing = false,
  onChoosing,
  register,
  onOver,
  onLoadAll,
  onOpenTrace,
  say,
}) {
  const topicId = given.topic?.id ?? null;
  const {
    list,
    mine,
    say: keep,
    turnOf,
  } = useVerdicts({ projectId, topicId, reading: given, at });
  const reading = useMemo(
    () => (given.verdicts === list ? given : { ...given, verdicts: list }),
    [given, list],
  );
  const whole = exchanges.length >= (total ?? 0);
  const over = useMemo(
    () => readingOver(exchanges, reading, { calls, whole }),
    [exchanges, reading, calls, whole],
  );
  const send = useRef(onOver);
  send.current = onOver;
  const partial = Boolean(reading.partial);
  useLayoutEffect(() => {
    send.current(over, partial);
  }, [over, partial]);
  useLayoutEffect(() => () => send.current(null), []);

  // The same results as the tab shows, once it or the screen has read them:
  // nothing is asked for here, and it is the tab's own read all the same.
  const results = useSessionEvals(given.unitId, { enabled: false });
  const session = useMemo(
    () => sessionResults(results.data?.pages),
    [results.data],
  );
  // One that still runs may fail, as may those of turns that are not loaded.
  const pages = results.data?.pages ?? [];
  const read = pages.flatMap((page) => page?.items ?? []).length;
  const isAll =
    !evalsUnread && whole && !results.hasNextPage && session.length === read;

  const broke = reading.diagnosis.broke_turn ?? null;
  const numberOf = useCallback(
    (turn) => {
      const named = reading.named.find((item) => item.turn === turn);
      const found = exchanges.find((item) => item.traceId === named?.traceId);
      return found ? found.index + 1 : null;
    },
    [reading.named, exchanges],
  );
  const wrong = isWrong(list[0]);
  const answers = can && exchanges.length > 0 && !given.partial;
  const box = useRef(null);
  const tell = (word) =>
    say(
      word
        ? stateWords({ ...word, mine: true }, broke, numberOf)
        : "Your answer is taken back.",
    );
  const answer = (word, { key = false } = {}) => {
    const was = mine;
    const next = pressed(mine, word);
    onChoosing?.(false);
    keep(next);
    tell(next);
    if (!key) return;
    // A letter is quickly pressed by mistake: it says so, with a way back.
    enqueueSnackbar(
      next ? `Reading marked ${next.verdict}` : "Your answer is taken back",
      {
        action: (id) => (
          <Button
            color="inherit"
            size="small"
            onClick={() => {
              closeSnackbar(id);
              keep(was && { ...WRONG, ...was });
            }}
          >
            Undo
          </Button>
        ),
      },
    );
  };
  const place = useCallback(
    (where) => {
      const next = placed(mine, where);
      keep(next);
      say(stateWords({ ...next, mine: true }, broke, numberOf));
      box.current
        ?.querySelector("[data-judge='wrong']")
        ?.focus({ preventScroll: true });
    },
    [mine, keep, say, broke, numberOf],
  );
  // The turn somebody chose in the list, in the reading's own count.
  const choose = useRef(null);
  choose.current = async (index) => {
    const exchange = exchanges.find((item) => item.index === index);
    onChoosing?.(false);
    const turn = exchange ? await turnOf(exchange.traceId) : null;
    if (turn === null) {
      enqueueSnackbar("Not saved: that turn couldn't be found. Try again.", {
        variant: "error",
      });
      return;
    }
    place({ turn });
  };
  useLayoutEffect(() => {
    register?.((index) => choose.current(index));
    return () => register?.(null);
  }, [register]);

  // A turn is chosen only for as long as it is asked for: one's own answer can
  // go by itself, taken back or not saved.
  const asksWhat = Boolean(
    answers &&
      over?.failed &&
      isWrong(mine) &&
      !mine.nothing_broke &&
      !isPlaced(mine),
  );
  const stopChoosing = useRef(onChoosing);
  stopChoosing.current = onChoosing;
  useEffect(() => {
    if (choosing && !asksWhat) stopChoosing.current?.(false);
  }, [choosing, asksWhat]);

  const { removal, remove, busy } = useRemoval({
    projectId,
    reading: given,
    given: ways,
  });
  // R and W write only while the focus is in the reading.
  const onKeyDown = (event) => {
    const word = { r: RIGHT, w: WRONG }[event.key.toLowerCase()];
    if (!word || !answers || event.repeat || typing(event.target)) return;
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey)
      return;
    event.preventDefault();
    event.stopPropagation();
    answer(word, { key: true });
  };

  const items = useMemo(
    () => (over ? misfits({ over, reading, exchanges, total, one }) : []),
    [over, reading, exchanges, total, one],
  );
  if (!over || hidden) return null;
  const words = exchanges.length > 0;
  const lone = words && (total ?? exchanges.length) < 2;
  const by = wrong && list[0].turn !== null ? list[0] : null;
  const person = by && (by.mine ? "you" : by.by?.name || "a teammate");
  const wanted = wantedOf(reading.diagnosis);
  const endings = endingsOf({
    over,
    reading,
    labels,
    exchanges,
    whole: words && (total ?? 0) <= exchanges.length,
  });
  const evals = evalsRow({
    over,
    reading,
    exchanges,
    session,
    isAll,
    isUnread: evalsUnread,
    one,
  });
  const { topic } = reading;
  const elsewhere = Boolean(ways?.topicId) && ways.topicId !== topic?.id;
  const review = (id) => (
    <>
      <Review
        id={id}
        list={list}
        broke={broke}
        numberOf={numberOf}
        mine={mine}
        can={answers}
        onAnswer={answer}
      />
      {asksWhat && (
        <WhatIsRight
          choosing={choosing}
          // The turns of a recorded call are one trace, which can't be told
          // apart in a word that names one.
          turns={new Set(exchanges.map((item) => item.traceId)).size}
          wide={wide}
          onChoosing={onChoosing}
          onPlace={place}
          same={broke}
        />
      )}
    </>
  );
  // `id`: it is what names the screen for a screen reader.
  const claim = ({ id = "", inFull = false } = {}) => (
    <>
      <Sentence over={over} id={id ? `${id}-why` : undefined} />
      {words && <Spots over={over} lone={lone} by={person} one={one} />}
      {!inFull && review(id ? `${id}-state` : undefined)}
      <Audit items={items} onLoadAll={onLoadAll} onOpenTrace={onOpenTrace} />
      <dl>
        {wanted &&
          (inFull || !(wide && isEchoed(reading.diagnosis, exchanges))) && (
            <Row label="Wanted">
              <Ticks text={wanted} />
            </Row>
          )}
        <Ending key={given.unitId} endings={endings} inFull={inFull} />
        {evals && (
          <Row label="Evals">
            {evals.missed ? (
              <strong>{`${evals.text} No eval failed it.`}</strong>
            ) : (
              evals.text
            )}
          </Row>
        )}
        <TopicRows
          projectId={projectId}
          unitId={given.unitId}
          topic={topic}
          lens={given.lens}
          one={one}
          can={can && !elsewhere}
          wrong={wrong}
          removal={removal}
          onRemove={remove}
          busy={busy}
        />
      </dl>
      {inFull && review()}
    </>
  );
  const mark = wrong ? "" : undefined;
  return (
    <>
      {(wide || !barred) && (
        // What is pressed here are the buttons in it: this only listens for
        // the two keys that answer while the focus is on one of them.
        <Box
          ref={box}
          className="claimed"
          sx={claimSx}
          data-wrong={mark}
          onKeyDown={onKeyDown}
        >
          <h2 id="session-reading" dir="auto">
            <Ticks text={over.title} />
          </h2>
          {claim({ id: "session-reading" })}
        </Box>
      )}
      {!wide && (
        <Box
          className="stuck"
          sx={stuckSx}
          data-on={barred ? "" : undefined}
          data-barred={barred ? "" : undefined}
          data-wrong={mark}
          onKeyDown={onKeyDown}
        >
          <Press
            className="st"
            aria-expanded={told}
            onClick={() => onTold(!told)}
          >
            <span dir="auto">
              <Ticks text={over.title} />
            </span>
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={12}
              className="iconify chevron"
            />
          </Press>
          {told && <div className="told">{claim({ inFull: true })}</div>}
        </Box>
      )}
    </>
  );
}
SessionReading.propTypes = {
  projectId: PropTypes.string.isRequired,
  reading: PropTypes.object.isRequired,
  at: PropTypes.number,
  exchanges: PropTypes.array.isRequired,
  total: PropTypes.number,
  calls: PropTypes.instanceOf(Map),
  // There are, or may be, evals of the whole session that nobody read yet.
  evalsUnread: PropTypes.bool,
  wide: PropTypes.bool,
  barred: PropTypes.bool,
  told: PropTypes.bool,
  onTold: PropTypes.func,
  // Laid over the words, but not shown: while somebody answers labels.
  hidden: PropTypes.bool,
  one: PropTypes.string,
  // The project's words for the outcomes.
  labels: PropTypes.object,
  can: PropTypes.bool,
  // {topicId, run, movedFrom, onUndo}: the opener removes it from its topic
  // itself.
  removal: PropTypes.object,
  choosing: PropTypes.bool,
  onChoosing: PropTypes.func,
  register: PropTypes.func,
  onOver: PropTypes.func.isRequired,
  onLoadAll: PropTypes.func,
  onOpenTrace: PropTypes.func,
  say: PropTypes.func.isRequired,
};
