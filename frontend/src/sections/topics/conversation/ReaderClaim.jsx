import React, {
  useCallback,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  aboutQuote,
  chooseTurns,
  folds,
  gapName,
  isRedAt,
  MANY,
  misfits,
  noOf,
  quotesOf,
  withQuotes,
} from "./readerModel";
import { useReader } from "./readerContext";
import { CutTip, Door, Letter, Press, Square } from "./ReaderParts";
import { count, find, same, sizeOf, tidy, tied } from "./readerText";
import { dayAndClock, lasted, money } from "./readerWords";
import { BrokeByLine, VerdictLine } from "./ReadingVerdict";
import { useVerdict } from "./verdictContext";
import { brokeNow, hereName, hereWords } from "./verdictWords";

// The claim: what went wrong, in a few words and in a sentence, who says so,
// what does not fit, what the user wanted and how it ended. Beside two
// columns the user's side of the conversation is its table of contents, one
// line a turn; in one column the same turns stand as numbers over the words.

const WHO = { user: "User", agent: "Agent", tool: "Tool" };

// The names and numbers of the sentence that stand in the conversation, each
// a way there. A comma or a bracket beside one stays on its line.
function Named({ text, doors }) {
  const out = [];
  let done = 0;
  doors.forEach((door) => {
    const [, lead] = /(\S*)$/.exec(text.slice(done, door.from));
    const [tail] = /^\S*/.exec(text.slice(door.to));
    out.push(text.slice(done, door.from - lead.length));
    const way = <Door door={door} words={text.slice(door.from, door.to)} />;
    const next = doors.find((one) => one.from > door.from)?.from ?? Infinity;
    const end = Math.min(door.to + tail.length, next);
    done = lead.length + end - door.from > 48 ? door.to : end;
    out.push(
      <span className="glue" key={door.from}>
        {lead}
        {way}
        {text.slice(door.to, done)}
      </span>,
    );
  });
  return (
    <>
      {out}
      {text.slice(done)}
    </>
  );
}
Named.propTypes = {
  text: PropTypes.string.isRequired,
  doors: PropTypes.array.isRequired,
};

/** The sentence, and where no list of turns stands under it the letters of
 * its quotes, tied to its last two words. What is underlined in it stands in
 * the conversation and leads there. */
export function Sentence({ id, letters = true }) {
  const { model } = useReader();
  const quotes =
    letters && model.msgs.length ? model.ev.filter((v) => v.msg) : [];
  if (!model.why) return null;
  // What is tied to the letters comes after the last name, with its comma.
  const named = model.doors.at(-1)?.to ?? 0;
  const last = named && named + /^\S*/.exec(model.why.slice(named))[0].length;
  const [between, tail] = tied(model.why.slice(last));
  const words = model.why.slice(0, last) + between;
  return (
    <p className={`why${model.unread ? " alone" : ""}`} dir="auto" id={id}>
      <Named text={words} doors={model.doors} />
      {quotes.length ? (
        <span className="glue">
          {tail}
          <span className="nums">
            {quotes.map((v) => (
              <Letter key={v.n} v={v} to="words" />
            ))}
          </span>
        </span>
      ) : (
        tail
      )}
    </p>
  );
}
Sentence.propTypes = { id: PropTypes.string, letters: PropTypes.bool };

export const State = ({ id }) => {
  const { model } = useReader();
  return model.unread ? null : <VerdictLine id={id} />;
};
State.propTypes = { id: PropTypes.string };

/** What does not fit between the reading and the words: nothing is said
 * where everything fits. */
export function Misfits() {
  const { model, act } = useReader();
  const all = useMemo(() => misfits(model), [model]);
  if (!all.length) return null;
  return (
    <ul className="audit">
      {all.map((one) => (
        <li key={one.text}>
          <Iconify icon="solar:danger-circle-linear" width={14} />
          <span>
            {one.text}
            {one.ref && (
              <Press className="ref" onClick={() => act.go(one.ref.n)}>
                {one.ref.text}
              </Press>
            )}
            {one.rest}
            {one.quote && <bdi>{`“${one.quote}”`}</bdi>}
          </span>
        </li>
      ))}
    </ul>
  );
}

/** Said before the sentence, for it changes what the sentence is worth: none
 * of the reading's quotes stands in the conversation. */
export function Unfounded() {
  const { model } = useReader();
  if (!model.unfounded) return null;
  const n = model.ev.length;
  const quotes = {
    1: "Its one quote is not",
    2: "Neither of its two quotes is",
  };
  return (
    <p className="none">
      <Iconify icon="solar:danger-circle-linear" width={14} />
      <span>
        {`${quotes[n] ?? `None of its ${n} quotes is`} in this ${model.one}.`}
      </span>
    </p>
  );
}

const Row = ({ label, children }) => (
  <div>
    <dt>{label}</dt> <dd dir="auto">{children}</dd>
  </div>
);
Row.propTypes = { label: PropTypes.string, children: PropTypes.node };

// How it ended and how the user took it, in a word or in the whole
// sentence: one thought, one row. The button stays with the last word.
function Ending({ full, button }) {
  const { model, act } = useReader();
  const row = (full && model.endingMore) || model.ending;
  if (!row) return null;
  const more = button && model.endingMore && row.user;
  const [most, last] = tied(row.user || "", 1);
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
              onClick={act.toggleEnding}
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
Ending.propTypes = { full: PropTypes.bool, button: PropTypes.bool };

/** Wanted, how it ended, the evals. */
export function Facts({ full = false, inPlace = false }) {
  const { model, wide } = useReader();
  // The user's first message says the same in the same words and stands
  // beside it in two columns: once is enough.
  const first = model.msgs.find((message) => message.role === "user");
  const echoed = wide && !inPlace && same(model.want, first?.text);
  const wanted = model.want && !echoed;
  if (!wanted && !model.ending && !model.evals) return null;
  return (
    <dl>
      {wanted && <Row label="Wanted">{model.want}</Row>}
      <Ending full={full || inPlace} button={!inPlace} />
      {model.evals && !inPlace && (
        <Row label="Evals">
          {model.evals.unnoticed && (
            <>
              <strong>{model.evals.unnoticed}</strong>{" "}
            </>
          )}
          {model.evals.text}
        </Row>
      )}
    </dl>
  );
}
Facts.propTypes = { full: PropTypes.bool, inPlace: PropTypes.bool };

/** Two quiet lines: the model or the prompt version, with every attribute in
 * the tooltip; day and time, length, tokens, cost. */
export function Numbers({ listed }) {
  const { model } = useReader();
  const metrics = model.diagnosis?.metrics ?? {};
  const chips = (model.data.chips ?? []).filter((chip) => chip?.value);
  const first =
    chips.find((chip) => chip.key === "prompt_version") ||
    chips.find((chip) => chip.key === "model") ||
    chips[0];
  const facts = [
    model.startedAt && dayAndClock(model.startedAt),
    !listed && metrics.duration_ms > 0 && lasted(metrics.duration_ms),
    metrics.tokens > 0 && count(metrics.tokens, "token"),
    money(metrics.cost_usd),
  ].filter(Boolean);
  if (!first && !facts.length) return null;
  return (
    <div className="facts">
      {first && (
        <p>
          <Tooltip
            arrow
            describeChild
            title={chips
              .map((chip) => `${chip.label || chip.key}: ${chip.value}`)
              .join(" · ")}
          >
            {/* The tooltip holds what is written nowhere else, so the
                keyboard reaches it. */}
            <span className="about" tabIndex={0}>
              <span>{`${first.key === "prompt_version" ? "Prompt " : ""}${first.value}`}</span>
              {chips.length > 1 && <span>{`, ${chips.length - 1} more`}</span>}
            </span>
          </Tooltip>
        </p>
      )}
      {facts.length > 0 && (
        <p>
          {facts.map((fact, k) => (
            <React.Fragment key={fact}>
              {k > 0 && " "}
              <span>{fact}</span>
            </React.Fragment>
          ))}
        </p>
      )}
    </div>
  );
}
Numbers.propTypes = { listed: PropTypes.bool };

/** What one can do with this conversation: at the foot of the claim, or at
 * the end of the words in one column. */
export function Actions({ actions, moved }) {
  const quiet = actions.find((one) => one.quiet);
  // A disabled button gives its tooltip no event.
  const tipOf = (one) => (one.busy ? "" : one.tip || "");
  return (
    <div className="actions">
      {actions
        .filter((one) => !one.quiet)
        .map((one) => (
          <Tooltip key={one.id} title={tipOf(one)} arrow describeChild>
            <Button
              variant="outlined"
              color="inherit"
              size="medium"
              disabled={one.busy}
              onClick={one.onClick}
            >
              {one.text}
            </Button>
          </Tooltip>
        ))}
      {moved ? (
        <div className="moved" role="status">
          <span>
            <span className="tn">{`Moved out of ${moved.from}`}</span>
            <span>The reading itself stays.</span>
          </span>
          {moved.onUndo && (
            <Press className="ref" data-act="undo" onClick={moved.onUndo}>
              Undo
            </Press>
          )}
        </div>
      ) : (
        quiet && (
          <Tooltip title={tipOf(quiet)} arrow describeChild>
            <Button
              className="quietly"
              data-act={quiet.id}
              variant="text"
              color="inherit"
              size="medium"
              disabled={quiet.busy}
              onClick={quiet.onClick}
            >
              {quiet.text}
            </Button>
          </Tooltip>
        )
      )}
    </div>
  );
}
Actions.propTypes = {
  // [{id, text, tip, onClick, quiet, busy}]
  actions: PropTypes.array.isRequired,
  // {from, onUndo}: it was moved out of its topic here.
  moved: PropTypes.object,
};

/** Opens or folds every reply but the one that broke. */
export function AllReplies({ allOpen }) {
  const { model, act } = useReader();
  const any = useMemo(
    () => model.turns.some((x) => x.n !== model.home && folds(model, x)),
    [model],
  );
  return any ? (
    <Press className="text all" onClick={act.toggleAll}>
      {allOpen ? "Fold replies" : "Show replies"}
    </Press>
  ) : null;
}
AllReplies.propTypes = { allOpen: PropTypes.bool };

// ---- The turns: the way through the conversation ----

const LINE = 26;
const QUOTE = 24;
const LEAST_ROOM = 208;
const TWO_LINES = 44;

// How much room a list of turns has is measured in the page. Until then a
// short one gets all it needs, and of a long one no more is drawn than a
// drawer can hold.
const roomAtFirst = (model) => (model.turns.length > MANY ? 900 : Infinity);

// What a turn says beside its own line: a quote of the user stands in that
// line, others under it, and in words where it broke when no quote shows it.
function under(model, n) {
  const mine = quotesOf(model, model.turns[n - 1].msgs);
  const said = mine.find((v) => v.msg.role === "user");
  return {
    said,
    rest: mine.filter((v) => v !== said),
    bare: n === model.brokeAt && !mine.some((v) => v.red),
  };
}

const isLong = (v) => v.red && sizeOf(tidy(v.q)) > TWO_LINES;

// The arrows go from line to line and the words follow; Page Up and Page
// Down go ten turns.
function useArrows(reading) {
  const { model, act } = useReader();
  return useCallback(
    (event) => {
      const button = event.target.closest?.("button");
      const list = event.currentTarget;
      if (!button || event.altKey || event.ctrlKey || event.metaKey) return;
      const N = model.turns.length;
      const way = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[
        event.key
      ];
      const far = {
        Home: 1,
        End: N,
        PageUp: Math.max(1, reading - 10),
        PageDown: Math.min(N, reading + 10),
      }[event.key];
      if (!way && !far) return;
      event.preventDefault();
      event.stopPropagation();
      if (far) {
        act.go(far, undefined, `[data-go="${far}"]`);
        return;
      }
      const all = [...list.querySelectorAll("button")];
      const to = all[all.indexOf(button) + way];
      if (!to) return;
      const { go, v, at } = to.dataset;
      if (v) {
        act.toWords(v, { focus: `.tl[data-v="${v}"]` });
      } else if (to.classList.contains("skip")) to.focus();
      else {
        const line = `[data-go="${go}"]${at ? "[data-at]" : ""}`;
        act.go(Number(go), at, line);
      }
    },
    [model, act, reading],
  );
}

function TurnLine({ x, reading, first }) {
  const { model, act } = useReader();
  const { said } = under(model, x.n);
  const isUser = x.first.role === "user";
  const here = hereName(model, x.n, useVerdict());
  const further = said && (find(said.msg.text, said.q)?.a ?? 0) > 3;
  const name = `Turn ${x.no}${here}${withQuotes(model, x.msgs)}: ${x.says.slice(0, 160)}`;
  return (
    <CutTip>
      <Press
        className={`tl${isUser ? "" : " dim"}`}
        data-go={x.n}
        tabIndex={reading || first ? 0 : -1}
        aria-current={reading ? "true" : undefined}
        aria-label={name}
        onClick={(event) => act.openTurn(x.n, event.detail === 0)}
      >
        <span className="n">{x.no}</span>
        <span className="t">
          {said ? (
            <>
              {further && "… "}
              <span className="q">{tidy(said.q)}</span>
            </>
          ) : (
            `${isUser ? "" : `${WHO[x.first.role]}: `}${x.says.slice(0, 220)}`
          )}
        </span>
        {said && (
          <i className="sq" data-v={said.n}>
            {said.n}
          </i>
        )}
      </Press>
    </CutTip>
  );
}
TurnLine.propTypes = {
  x: PropTypes.object.isRequired,
  reading: PropTypes.bool,
  first: PropTypes.bool,
};

const Note = ({ children, mark }) => (
  <li className="tl skip">
    <span className="n">{mark}</span>
    <span className="t">{children}</span>
  </li>
);
Note.propTypes = { children: PropTypes.node, mark: PropTypes.string };

/**
 * One line a turn, in the user's own words, and under it what the reading
 * quotes of the agent: one sees what was asked, where it broke and how the
 * user went on without a scroll. `room` is the height the lines have.
 */
function Lines({ reading, room }) {
  const { model, act } = useReader();
  const verdict = useVerdict();
  const quiet =
    model.brokeAt === model.turns.length && Boolean(model.msgs.at(-1)?.broke);
  const free = room - (quiet ? QUOTE : 0);
  const cost = (two) => (n) => {
    const { rest, bare } = under(model, n);
    const { unseen } = model.turns[n - 1];
    const noted = unseen !== (model.turns[n - 2]?.unseen ?? null);
    const named = verdict.at === n && n !== model.brokeAt;
    return (
      LINE +
      (noted ? QUOTE : 0) +
      QUOTE * (rest.length + (bare || named ? 1 : 0)) +
      (two ? 18 * rest.filter(isLong).length : 0)
    );
  };
  // The words that broke may take two lines, as long as no turn has to be
  // left out for it.
  const two =
    model.turns.length < 60 &&
    model.turns.reduce((sum, x) => sum + cost(true)(x.n), 0) <= free;
  const items = chooseTurns(model, {
    cost: cost(two),
    gap: LINE,
    room: Math.max(free, LEAST_ROOM),
    reading,
    also: verdict.at,
  });
  const onKeyDown = useArrows(reading);
  const shown = items.includes(reading);
  return (
    // The arrows move between its buttons, one Tab stop for all of them.
    <ol className={model.of > 99 ? "far" : undefined} onKeyDown={onKeyDown}>
      {items.map((n, k) => {
        if (n < 0) {
          return (
            <li key={n}>
              <Press
                className="tl skip"
                data-go={-n}
                tabIndex={-1}
                onClick={() => act.go(-n)}
              >
                <span className="n" aria-hidden="true">
                  …
                </span>
                <span className="t">{gapName(model, items, k)}</span>
              </Press>
            </li>
          );
        }
        const x = model.turns[n - 1];
        const before = model.turns[n - 2];
        const { rest, bare } = under(model, n);
        const lost =
          k > 0 && items[k - 1] === n - 1 ? x.no - noOf(model, n - 1) - 1 : 0;
        return (
          <React.Fragment key={n}>
            {x.unseen && x.unseen !== before?.unseen && !model.unread && (
              <Note>
                {x.unseen === "late"
                  ? "Came after the reading"
                  : "Not read by the AI"}
              </Note>
            )}
            {lost > 0 && (
              <Note mark="…">{`${count(lost, "turn")} not shown`}</Note>
            )}
            <li>
              <TurnLine x={x} reading={n === reading} first={!shown && !k} />
            </li>
            {bare && (
              <li>
                <Press
                  className={`tl qt bare${isRedAt(model, n, verdict) ? " red" : ""}`}
                  data-go={n}
                  data-at="reply"
                  tabIndex={-1}
                  onClick={() => act.go(n, "reply")}
                >
                  <span className="n">
                    <Iconify icon="solar:danger-circle-linear" width={14} />
                  </span>
                  <span className="t">{hereWords(model, n, verdict)}</span>
                </Press>
              </li>
            )}
            {rest.map((v) => (
              <li key={v.n}>
                <CutTip>
                  <Press
                    className={`tl qt${two && isLong(v) ? " two" : ""}`}
                    data-v={v.n}
                    data-to="words"
                    tabIndex={-1}
                    aria-label={`Quote ${v.n}, ${aboutQuote(model, v, verdict)}: ${tidy(v.q)}`}
                    onClick={(event) =>
                      act.toWords(v.n, { mouse: event.detail > 0 })
                    }
                  >
                    <span className="n">
                      <Square n={v.n} red={v.red} />
                    </span>
                    <span className="t">
                      <span className={`q${v.red ? " red" : ""}`}>
                        {tidy(v.q)}
                      </span>
                    </span>
                  </Press>
                </CutTip>
              </li>
            ))}
            <BrokeByLine n={n} />
          </React.Fragment>
        );
      })}
      {quiet && <Note>Nothing came after.</Note>}
    </ol>
  );
}
Lines.propTypes = {
  reading: PropTypes.number.isRequired,
  room: PropTypes.number.isRequired,
};

/**
 * The claim. In two columns it scrolls by itself, holds the list of the
 * turns and ends in the row of actions.
 */
export function Claim({ reading, full, actions, moved }) {
  const { model, wide } = useReader();
  // One turn too, where there is more to it than its question: the column has
  // the same shape in every conversation, and what was asked stays in sight.
  const listed =
    wide &&
    (model.turns.length > 1 ||
      model.ev.some((v) => v.msg) ||
      model.msgs.length > 2);
  const ref = useRef(null);
  // How much room the lines have: what the rest of the claim leaves.
  const [room, setRoom] = useState(() => roomAtFirst(model));
  const measure = useCallback(() => {
    const box = ref.current;
    if (!box?.clientHeight) return;
    const list = box.querySelector(".turns ol");
    const read = box.querySelector(".read");
    if (list && read) {
      const ways = box.querySelector(".ways")?.offsetHeight ?? 0;
      const last = read.lastElementChild.getBoundingClientRect().bottom;
      const top = box.getBoundingClientRect().top - box.scrollTop;
      const others = last - top + 20 - list.offsetHeight;
      setRoom(box.clientHeight - others - ways);
    }
    const more = box.scrollHeight - box.clientHeight - box.scrollTop > 4;
    box.toggleAttribute("data-on", wide && more);
  }, [wide]);
  useLayoutEffect(measure);
  useLayoutEffect(() => {
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [measure]);
  const ran = model.diagnosis?.metrics?.duration_ms;
  return (
    <section
      className="claim"
      aria-labelledby="reader-title"
      ref={ref}
      onScroll={measure}
    >
      <div className="read">
        <h2 id="reader-title" dir="auto">
          {model.title}
        </h2>
        <Unfounded />
        <Sentence id="reader-why" letters={!listed} />
        <State id="reader-state" />
        <Misfits />
        <Facts full={full} />
        {listed && (
          <nav className="turns" aria-label="Turns, use the arrow keys">
            <div className="lh">
              <h3>
                {`${count(model.of, "turn")}${ran > 0 ? ` in ${lasted(ran)}` : ""}`}
              </h3>
            </div>
            <Lines reading={reading} room={room} />
          </nav>
        )}
        {wide && <Numbers listed={listed} />}
      </div>
      {wide && (actions.length > 0 || moved) && (
        <div className="ways">
          <Actions actions={actions} moved={moved} />
        </div>
      )}
    </section>
  );
}
Claim.propTypes = {
  reading: PropTypes.number.isRequired,
  full: PropTypes.bool,
  actions: PropTypes.array.isRequired,
  moved: PropTypes.object,
};

/** One column: the turns as numbers, with the letters of their quotes. */
export function Rail({ reading, allOpen }) {
  const { model, act } = useReader();
  const verdict = useVerdict();
  const brokeAt = brokeNow(model, verdict);
  const ref = useRef(null);
  const [room, setRoom] = useState(() => roomAtFirst(model));
  useLayoutEffect(() => {
    const list = ref.current;
    const measure = () => {
      if (list.clientWidth) setRoom(list.clientWidth);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(list);
    return () => observer.disconnect();
  }, []);
  const onKeyDown = useArrows(reading);
  const items = chooseTurns(model, {
    cost: (n) =>
      Math.max(28, String(noOf(model, n)).length * 7 + 12) +
      2 +
      18 * quotesOf(model, model.turns[n - 1].msgs).length +
      (n === brokeAt ? 40 : 0),
    gap: LINE,
    room,
    reading,
    also: brokeAt,
  });
  const shown = items.includes(reading);
  return (
    <nav className="rail" aria-label="Turns, use the arrow keys">
      <span className="lab" aria-hidden="true">
        Turn
      </span>
      {/* The arrows move between its buttons, one Tab stop for all of them. */}
      <ol ref={ref} onKeyDown={onKeyDown}>
        {items.map((n, k) => {
          if (n < 0) {
            const name = gapName(model, items, k);
            return (
              <li key={n}>
                <Tooltip title={name} arrow>
                  <Press
                    className="skip"
                    data-go={-n}
                    tabIndex={-1}
                    aria-label={name}
                    onClick={() => act.go(-n)}
                  >
                    …
                  </Press>
                </Tooltip>
              </li>
            );
          }
          const x = model.turns[n - 1];
          const broke = n === brokeAt;
          const lost =
            k > 0 && items[k - 1] === n - 1 && x.no - noOf(model, n - 1) > 1;
          return (
            <li key={n}>
              {lost && (
                <span className="miss" aria-hidden="true">
                  …
                </span>
              )}
              <Tooltip title={x.says.slice(0, 110)} arrow>
                <Press
                  className={broke && isRedAt(model, n, verdict) ? "red" : ""}
                  data-go={n}
                  tabIndex={n === reading || (!shown && !k) ? 0 : -1}
                  aria-current={n === reading ? "true" : undefined}
                  aria-label={`Turn ${x.no}${hereName(model, n, verdict)}${withQuotes(model, x.msgs)}`}
                  onClick={(event) => act.openTurn(n, event.detail === 0)}
                >
                  <span className="no1">{x.no}</span>
                  {broke && <em>broke</em>}
                  {quotesOf(model, x.msgs).map((v) => (
                    <Square key={v.n} n={v.n} red={v.red} />
                  ))}
                </Press>
              </Tooltip>
            </li>
          );
        })}
      </ol>
      <AllReplies allOpen={allOpen} />
    </nav>
  );
}
Rail.propTypes = {
  reading: PropTypes.number.isRequired,
  allOpen: PropTypes.bool,
};

/** One column, once the claim has scrolled away: its title in a thin bar,
 * which opens the claim in place, over the words. */
export function Stuck({ told }) {
  const { model, act } = useReader();
  return (
    <div className="stuck">
      <Press className="st" aria-expanded={told} onClick={act.toggleTold}>
        <span dir="auto">{model.title}</span>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={12}
          className="iconify chevron"
        />
      </Press>
      {told && (
        <div className="told">
          <Unfounded />
          <Sentence />
          <Misfits />
          <Facts inPlace />
          <State />
        </div>
      )}
    </div>
  );
}
Stuck.propTypes = { told: PropTypes.bool };
