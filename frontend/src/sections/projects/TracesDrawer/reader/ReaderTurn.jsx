import React, {
  createContext,
  startTransition,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { MarkdownBody } from "src/sections/common/SafeMarkdown/SafeMarkdown";
import { copyToClipboard } from "src/utils/utils";
import {
  drawnOf,
  failuresOf,
  isBrief,
  isQuoted,
  lettersOf,
  MANY,
  namedLines,
  pastedCode,
  quotesIn,
  repeatOf,
  repeatWords,
  replyOf,
  turnName,
  withQuotes,
} from "./conversationModel";
import useMiddleCut, { USUAL } from "./readerCut";
import { hideFolded, useReader } from "./readerContext";
import { FOLD, LETTER, lineOf, passages, rehypeReader } from "./readerMarks";
import {
  Findable,
  Fold,
  IconPress,
  Letter,
  MarkedText,
  Press,
  ToTurn,
} from "./ReaderParts";
import { asJson, count, grouped, lengthOf, plain, shapeOf } from "./readerText";
import { CallsLine, OwnStep, ToolList } from "./ToolCalls";
import {
  dayOf,
  exactMoney,
  lasted,
  later,
  moment,
  money,
  sameDay,
  time,
  WHO,
} from "./words";

// One turn of the conversation: a quiet line with its number, when it was, how
// long it took and what it cost, and the way into its trace; what the user
// said in a bubble at the right; the tool calls; the reply as plain text at
// the left. What somebody says of a turn (`over`) is laid over that: marked
// words with their letters, and a line above the reply it is about.

const GAP = 30 * 60000;
const LONG = 1500;
const NONE = [];
const EMPTY = new Set();

const copy = (text, said) => {
  copyToClipboard(text);
  enqueueSnackbar(said, { variant: "success" });
};

// ---- The line a turn begins with ----

function TurnHead({ turn, foldable, current, now, onFold, link, onOpenTrace }) {
  const { exchange, at, before, lone, runs, n } = turn;
  const { traceId, latencyMs, tokens, cost } = exchange;
  const facts = [
    at &&
      `${before && !sameDay(before, at) ? `${dayOf(at)}, ` : ""}${time(at)}`,
    latencyMs > 0 && lasted(latencyMs),
    tokens > 0 && count(tokens, "token"),
    money(cost),
  ].filter(Boolean);
  const exact = [at && moment(at), exactMoney(cost), `Trace ${traceId}`];
  return (
    <div className="th" data-now={now ? "" : undefined}>
      {!lone && <b aria-hidden="true">{n}</b>}
      {facts.length > 0 && (
        // Above the line: below it stand the words, and the mark where it broke.
        <Tooltip
          arrow
          placement="top"
          disableInteractive
          title={exact.filter(Boolean).map((line) => (
            <div key={line}>{line}</div>
          ))}
        >
          <span className="facts" dir="ltr">
            {facts.map((fact, k) => (
              <React.Fragment key={fact}>
                {k > 0 && " "}
                <span>{fact}</span>
              </React.Fragment>
            ))}
          </span>
        </Tooltip>
      )}
      <span className="acts">
        <span className="late">
          {foldable && (
            <IconPress
              icon="solar:chevrons-down-up-linear"
              name={`Fold the reply of turn ${n}`}
              tip="Fold the reply"
              onClick={onFold}
            />
          )}
          {!lone && link && (
            <IconPress
              icon="solar:link-linear"
              name={`Copy link to turn ${n}`}
              tip="Copy link to this turn"
              onClick={link}
            />
          )}
          {runs && (
            <IconPress
              icon="solar:hashtag-linear"
              name={`Copy the trace ID of turn ${n}`}
              tip="Copy trace ID"
              onClick={() => copy(traceId, "Trace ID copied")}
            />
          )}
        </span>
        {runs && (
          <Press
            className="text open1"
            aria-keyshortcuts={current ? "O" : undefined}
            onClick={onOpenTrace}
          >
            Open trace
            <Iconify icon="solar:arrow-right-up-linear" width={12} />
          </Press>
        )}
      </span>
    </div>
  );
}
TurnHead.propTypes = {
  turn: PropTypes.object.isRequired,
  foldable: PropTypes.bool,
  // It is the one being read.
  current: PropTypes.bool,
  // The match one is on stands in the source of this turn alone.
  now: PropTypes.bool,
  onFold: PropTypes.func,
  link: PropTypes.func,
  onOpenTrace: PropTypes.func,
};

// ---- What was said ----

// The full words of one side as they were sent, whatever is folded.
const CopyIt = ({ text, name }) => (
  <IconPress
    icon="solar:copy-linear"
    className="ib cp"
    name={`Copy the ${name}`}
    onClick={() =>
      copy(text, `${name[0].toUpperCase()}${name.slice(1)} copied`)
    }
  />
);
CopyIt.propTypes = {
  text: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
};

// What stands under a message whose words are not all here.
function Rest({ message, drawn, unavailable, onAll, onOpenTrace }) {
  const { cut } = message;
  if (unavailable) {
    return (
      <p className="note pv">
        <Iconify icon="solar:danger-triangle-linear" width={14} />
        <span>
          The full message could not be loaded. This is a shortened preview.
        </span>
      </p>
    );
  }
  if (drawn.of !== null) {
    return (
      <p className="note">
        {`${drawn.from ? grouped(drawn.text.length) : `The first ${grouped(drawn.text.length)}`} of ${grouped(drawn.of)} characters are shown. `}
        <Press className="ref" onClick={onAll}>
          Show all
        </Press>
      </p>
    );
  }
  return cut ? (
    <p className="note">
      {`The first ${grouped(cut)} characters are shown. `}
      <Press className="ref" onClick={onOpenTrace}>
        Open trace
      </Press>
    </p>
  ) : null;
}
Rest.propTypes = {
  message: PropTypes.object.isRequired,
  drawn: PropTypes.object.isRequired,
  unavailable: PropTypes.bool,
  onAll: PropTypes.func,
  onOpenTrace: PropTypes.func,
};

const label = (role) => (
  <span className="sr" data-testid="session-turn-label">
    {WHO[role]}
  </span>
);
const hookOf = (turn, role) => ({
  "data-testid": "session-turn",
  "data-turn-key": `${turn.exchange.traceId}:${role}`,
  "data-role": role,
});

// The user's words are shown as they were typed, never read as Markdown. Code
// they pasted is set as code; a long message is cut in its middle.
function UserWords({ turn, k, marks, soft, find, raw, view, onOpenTrace }) {
  const { model, lang, rows } = useReader();
  const ref = useRef(null);
  const message = turn.exchange.messages[k];
  const text = message.text.trim();
  const shift = message.text.indexOf(text);
  const hits = useMemo(
    () =>
      (find?.ranges.get(k) ?? NONE).map((one) => ({
        ...one,
        start: one.start - shift,
        end: one.end - shift,
      })),
    [find, k, shift],
  );
  const whole = view.whole.has(k);
  // Which part of a long message is shown goes by the quotes in it, but not
  // by those that came while it was in sight.
  const eyes = soft ? NONE : marks;
  const drawn = useMemo(
    () =>
      whole || hits.length || raw
        ? { text, from: 0, of: null }
        : drawnOf(text, eyes),
    [text, eyes, whole, hits, raw],
  );
  const code = useMemo(
    () => (raw ? null : pastedCode(model.codes(), drawn.text)),
    [model, raw, drawn],
  );
  const cuts = useMiddleCut(ref, {
    whole: whole || hits.length > 0,
    stamp: `${drawn.text.length}-${quotesIn(eyes).length}-${raw}`,
    ...(rows?.get(turn.index) ?? USUAL),
  });
  const open = () => view.toggle("whole", k);
  return (
    <div className="ask" data-m={k} {...hookOf(turn, "user")}>
      {label("user")}
      <div className="say">
        {text && <CopyIt text={message.text} name="message" />}
        {text ? (
          <div
            className={`bub${raw ? " typed" : ""}`}
            dir="auto"
            lang={lang}
            ref={ref}
          >
            <MarkedText
              text={drawn.text}
              marks={marks}
              code={code}
              hits={hits}
              current={find?.current ?? null}
              cuts={cuts}
              onCut={open}
            />
          </div>
        ) : (
          <p className="empty">No words in this message</p>
        )}
      </div>
      {whole && (
        <Fold open onClick={open}>
          Fold
        </Fold>
      )}
      <Rest
        message={message}
        drawn={drawn}
        unavailable={turn.exchange.unavailable.includes("input")}
        onAll={open}
        onOpenTrace={onOpenTrace}
      />
    </div>
  );
}
UserWords.propTypes = {
  turn: PropTypes.object.isRequired,
  k: PropTypes.number.isRequired,
  marks: PropTypes.array.isRequired,
  soft: PropTypes.bool,
  find: PropTypes.object,
  raw: PropTypes.bool,
  view: PropTypes.object.isRequired,
  onOpenTrace: PropTypes.func,
};

// A third person on a recorded call is neither of the two: what they said
// stands between the others under a name of its own.
const OtherWords = ({ text, marks }) => (
  <p className="own" dir="auto">
    <MarkedText text={`${WHO.other}: ${text.trim()}`} marks={marks} />
  </p>
);
OtherWords.propTypes = {
  text: PropTypes.string.isRequired,
  marks: PropTypes.array.isRequired,
};

// ---- What stands above a reply ----

// A plain fact the page finds by comparing the words itself.
function Repeated({ turn, k, closely }) {
  const { model } = useReader();
  const held = repeatOf(model, turn, k, closely);
  if (!held) return null;
  return (
    <p className="cmp">
      <span dir="ltr">
        {repeatWords(held)}
        <ToTurn n={held.of} end="." />
      </span>
    </p>
  );
}
Repeated.propTypes = {
  turn: PropTypes.object.isRequired,
  k: PropTypes.number.isRequired,
  closely: PropTypes.bool,
};

// A sentence of what is laid over the words, with its way to a turn or to
// marked words.
function NoteLine({ note: { text, to, rest } }) {
  const { act } = useReader();
  return (
    <p className="cmp">
      <span dir="ltr">
        {text}
        {to && (
          <Press
            className="ref"
            data-v={to.v}
            onClick={(event) =>
              to.v
                ? act.toWords(to.v, { mouse: event.detail > 0 })
                : act.go(to.index, to.at)
            }
          >
            <bdi>{to.text}</bdi>
          </Press>
        )}
        {rest}
      </span>
    </p>
  );
}
NoteLine.propTypes = { note: PropTypes.object.isRequired };

function Here({ here, children }) {
  return (
    <div className={`here${here.red ? "" : " off"}`}>
      <h4 className="what">
        <Iconify icon="solar:danger-circle-linear" width={16} />
        <span dir="ltr">
          <strong>{here.text}</strong>
          {here.reason && `: ${here.reason}`}
        </span>
      </h4>
      {children}
      {here.notes.map((note) => (
        <NoteLine key={note.text} note={note} />
      ))}
    </div>
  );
}
Here.propTypes = {
  here: PropTypes.object.isRequired,
  children: PropTypes.node,
};

// ---- The reply ----

const FoldsContext = createContext(null);

// The two elements marking and folding put into a message.
const MarkLetter = ({ "data-v": n, "data-red": red }) => (
  <Letter n={n} red={red !== undefined} />
);
MarkLetter.propTypes = {
  "data-v": PropTypes.string,
  "data-red": PropTypes.string,
};

function FoldedBlocks({
  "data-key": key,
  "data-label": name,
  "data-in": place,
}) {
  const openFold = useContext(FoldsContext);
  const kind = { code: "more lines", "": "more tuck" }[place] ?? "more";
  const fold = (
    // Going to words that are folded away presses it (useReaderPlace).
    <Fold className={kind} data-fold={key} onClick={() => openFold(key)}>
      {name}
    </Fold>
  );
  if (place === "list") return <li className="gap">{fold}</li>;
  return place === undefined ? <div className="gap">{fold}</div> : fold;
}
FoldedBlocks.propTypes = {
  "data-key": PropTypes.string,
  "data-label": PropTypes.string,
  "data-in": PropTypes.string,
};
const EXTRA = { [LETTER]: MarkLetter, [FOLD]: FoldedBlocks };

function ReplyWords({ turn, k, text, marks, soft, find, view, onDrawn }) {
  const { model, lang } = useReader();
  const ref = useRef(null);
  const made = useRef({ folds: 0, hits: 0 });
  const whole = view.whole.has(k);
  const folds = view.folds.get(k) ?? EMPTY;
  const ranges = find?.ranges.get(k);
  // A reply that is one piece of JSON is data, not prose.
  const shown = useMemo(() => {
    const data = asJson(text);
    return data ? `\`\`\`json\n${data}\n\`\`\`` : text;
  }, [text]);
  const query = ranges?.length ? find.query : null;
  const current = ranges?.some((one) => one.index === find.current)
    ? find.current
    : null;
  const plugins = useMemo(
    () => [
      rehypeReader({
        marks,
        whole,
        // What was folded stays so when marks come in under the eye.
        blind: soft,
        open: folds,
        named: (lines) => namedLines(model, turn, k, lines),
        hits: query && {
          query,
          indexes: ranges.map((one) => one.index),
          current,
        },
        onDrawn: (drawn) => {
          made.current = drawn;
        },
      }),
    ],
    [model, turn, k, marks, soft, whole, folds, query, ranges, current],
  );
  useLayoutEffect(() => {
    hideFolded(ref.current);
    onDrawn(made.current);
  });
  return (
    <FoldsContext.Provider value={(key) => view.openFold(k, key)}>
      <div ref={ref}>
        <MarkdownBody
          size="reading"
          text={shown}
          lang={lang}
          plugins={plugins}
          extra={EXTRA}
        />
      </div>
    </FoldsContext.Provider>
  );
}
ReplyWords.propTypes = {
  turn: PropTypes.object.isRequired,
  k: PropTypes.number.isRequired,
  text: PropTypes.string.isRequired,
  marks: PropTypes.array.isRequired,
  soft: PropTypes.bool,
  find: PropTypes.object,
  view: PropTypes.object.isRequired,
  onDrawn: PropTypes.func.isRequired,
};

// A folded reply: the passages somebody quotes, the first lines of the answer
// to an objection, or one line with its first words.
function FoldedReply({ text, marks, answers, prior, onOpen }) {
  const { lang } = useReader();
  const shape = useMemo(() => shapeOf(text), [text]);
  const button = <Fold onClick={onOpen}>{`Whole reply, ${shape}`}</Fold>;
  let body;
  if (quotesIn(marks).length) {
    body = (
      <>
        <span className="sr">In part: </span>
        <div className="around" lang={lang}>
          {passages(text, quotesIn(marks)).map((passage) => (
            <p key={passage} dir="auto">
              <MarkedText text={passage} marks={marks} />
            </p>
          ))}
        </div>
        {button}
      </>
    );
  } else if (answers) {
    body = (
      <>
        <span className="sr">In part: </span>
        <p className="some" dir="auto" lang={lang}>
          {plain(text).slice(0, 700)}
        </p>
        {button}
      </>
    );
  } else {
    body = (
      <Fold className={`folded${prior ? " prior" : ""}`} onClick={onOpen}>
        <span className="sr">Folded: </span>
        <span className="line" dir="auto" lang={lang}>
          <MarkedText text={lineOf(text, marks) || "Code"} marks={marks} />
        </span>
        <span className="size">{shape}</span>
      </Fold>
    );
  }
  return (
    <>
      {body}
      <Findable text={text} onFound={onOpen} />
    </>
  );
}
FoldedReply.propTypes = {
  text: PropTypes.string.isRequired,
  marks: PropTypes.array.isRequired,
  answers: PropTypes.bool,
  // It stands right above the turn the screen opened on.
  prior: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
};

function Reply({
  turn,
  k,
  over,
  soft,
  open,
  raw,
  find,
  view,
  prior,
  onOpen,
  onDrawn,
  onOpenTrace,
}) {
  const { lang, act } = useReader();
  const message = turn.exchange.messages[k];
  const text = message.text.trim();
  const marks = over?.marks.get(k) ?? NONE;
  const here = over?.here?.message === k ? over.here : null;
  const whole = view.whole.has(k);
  const hits = find?.ranges.get(k) ?? NONE;
  const eyes = soft ? NONE : marks;
  const drawn = useMemo(
    () =>
      whole || hits.length || raw
        ? { text, from: 0, of: null }
        : drawnOf(text, eyes),
    [text, eyes, whole, hits, raw],
  );
  const repeated = (
    <Repeated turn={turn} k={k} closely={Boolean(here) && !soft} />
  );
  return (
    <div
      className={`reply${open ? " open" : ""}${here?.red ? " broke" : ""}`}
      data-m={k}
      {...hookOf(turn, "agent")}
    >
      {here && soft && (
        <IconPress
          icon="solar:danger-circle-linear"
          size={16}
          className={here.red ? "sign" : "sign off"}
          name={here.text}
          onClick={() => act.go(turn.index, "reply")}
        />
      )}
      {here && !soft ? <Here here={here}>{repeated}</Here> : repeated}
      {label("agent")}
      {!text && <p className="empty">The agent sent no words</p>}
      {text && open && <CopyIt text={message.text} name="reply" />}
      {text && !open && (
        <FoldedReply
          text={text}
          marks={eyes}
          answers={!soft && over?.answers}
          prior={prior}
          onOpen={onOpen}
        />
      )}
      {text && open && raw && (
        <pre
          className="raw"
          dir="auto"
          lang={lang}
          tabIndex={0}
          aria-label="The reply as written"
        >
          <MarkedText
            text={message.text}
            marks={marks}
            hits={hits}
            current={find?.current ?? null}
          />
        </pre>
      )}
      {text && open && !raw && (
        <ReplyWords
          turn={turn}
          k={k}
          text={drawn.text}
          marks={marks}
          soft={soft}
          find={find}
          view={view}
          onDrawn={onDrawn}
        />
      )}
      {open && (
        <Rest
          message={message}
          drawn={drawn}
          unavailable={turn.exchange.unavailable.includes("output")}
          onAll={() => view.toggle("whole", k)}
          onOpenTrace={onOpenTrace}
        />
      )}
    </div>
  );
}
Reply.propTypes = {
  turn: PropTypes.object.isRequired,
  k: PropTypes.number.isRequired,
  over: PropTypes.object,
  soft: PropTypes.bool,
  open: PropTypes.bool,
  raw: PropTypes.bool,
  find: PropTypes.object,
  view: PropTypes.object.isRequired,
  prior: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onDrawn: PropTypes.func.isRequired,
  onOpenTrace: PropTypes.func,
};

// Under a reply stands only what is about it: the rest of it, and what evals
// say of this turn.
function Foot({ long, whole, words, evals, onWhole }) {
  if (!long && !evals.length) return null;
  return (
    <div className="foot">
      {long && (
        <Fold open={whole} onClick={onWhole}>
          {whole ? "Fold the reply" : `Whole reply, ${words}`}
        </Fold>
      )}
      {evals.length > 0 && (
        <span className="tev">
          {evals.map((one, k) => (
            <span className="chip" key={`${one.name}-${String(k)}`}>
              {`${one.name} ${one.result}`}
            </span>
          ))}
        </span>
      )}
    </div>
  );
}
Foot.propTypes = {
  long: PropTypes.bool,
  whole: PropTypes.bool,
  words: PropTypes.string,
  evals: PropTypes.array.isRequired,
  onWhole: PropTypes.func,
};

// ---- What is unfolded in a turn ----

const startView = () => ({
  whole: EMPTY,
  folds: new Map(),
  tools: EMPTY,
  steps: false,
});
const toggled = (set, one) => {
  const next = new Set(set);
  if (!next.delete(one)) next.add(one);
  return next;
};

// Long messages read whole and folds opened inside a reply, by message, and
// the calls whose input and result are read. The conversation keeps it, for a
// turn that leaves the page and comes back is as it was left.
function useView(id) {
  const { kept } = useReader();
  const [view, setView] = useState(() => kept?.get(id) ?? startView());
  useEffect(() => {
    kept?.set(id, view);
  }, [kept, id, view]);
  return useMemo(
    () => ({
      ...view,
      toggle: (key, one) =>
        setView((was) => ({ ...was, [key]: toggled(was[key], one) })),
      openFold: (k, key) =>
        setView((was) => {
          const folds = new Map(was.folds);
          folds.set(k, new Set(folds.get(k)).add(key));
          return { ...was, folds };
        }),
      showSteps: () => setView((was) => ({ ...was, steps: true })),
    }),
    [view],
  );
}

// ---- One turn ----

// Consecutive tool calls are one list: `[{k}]` or `[{calls, from}]`.
function partsOf(messages) {
  const parts = [];
  messages.forEach((message, k) => {
    const last = parts.at(-1);
    if (message.role !== "tool") parts.push({ k });
    else if (last?.calls) last.calls.push(message.tool);
    else parts.push({ from: k, calls: [message.tool] });
  });
  return parts;
}

const CALLS_STATE = {
  loading: "Loading tool calls...",
  failed: "Couldn't load the tool calls. ",
  toomany: "This trace holds more spans than can be listed here. ",
};

// The calls of a turn whose words came without them: one line, and the list
// once somebody asked for it.
function LoadedCalls({ exchange, calls, state, over, view, rests, onCalls }) {
  const { toolCount: n, failedToolCount: failed, failedTools } = exchange;
  if (n === 0) return null;
  const open = Boolean(calls || state);
  return (
    <div data-testid="session-tool-calls" className="called">
      <CallsLine
        n={n}
        failed={failed}
        names={failedTools}
        open={open}
        onClick={() => onCalls(!open)}
      />
      {!calls && state && (
        <p className="note" role={state === "loading" ? "status" : undefined}>
          {CALLS_STATE[state]}
          {state === "failed" && (
            <Press className="ref" onClick={() => onCalls(true)}>
              Retry
            </Press>
          )}
        </p>
      )}
      {calls?.length === 0 && (
        <p className="note">No tool calls in this trace</p>
      )}
      {calls?.length > 0 && (
        <ToolList
          calls={calls}
          marks={over?.callMarks}
          tight={Boolean(over?.here)}
          rests={rests}
          all={view.steps}
          opened={view.tools}
          onAll={view.showSteps}
          onToggle={(k) => view.toggle("tools", k)}
        />
      )}
    </div>
  );
}
LoadedCalls.propTypes = {
  exchange: PropTypes.object.isRequired,
  calls: PropTypes.array,
  state: PropTypes.oneOf(["loading", "failed", "toomany"]),
  over: PropTypes.object,
  view: PropTypes.object.isRequired,
  rests: PropTypes.bool,
  onCalls: PropTypes.func.isRequired,
};

function Turn({
  turn,
  open,
  raw,
  find,
  over,
  soft,
  home,
  prior,
  current,
  calls,
  callsState,
  callsOpen,
  shares,
  on,
}) {
  const { model } = useReader();
  const { exchange, n, at, before } = turn;
  // What came while the turn was in sight tints its words and nothing else.
  const laid = soft ? null : over;
  // `omitted`: what a long run or call left out for its size before this turn.
  const { messages, traceId, index, omittedBefore: omitted = 0 } = exchange;
  const view = useView(`${traceId}:${index}`);
  const [drawn, setDrawn] = useState({});
  const parts = useMemo(() => partsOf(messages), [messages]);
  const last = replyOf(exchange);
  const said = last < 0 ? null : messages[last];
  const isOpen = (k) =>
    open || raw || isBrief(messages[k].text, isQuoted(laid, k));
  // The calls came with the words, or are asked for: then they stand between
  // the question and the reply.
  const listed = messages.some((one) => one.role === "tool");
  // They came, but perhaps not all: no number is said, and where the rest is.
  // The calls of a trace that holds other turns too are not read as this one's.
  const partial = (listed || shares) && exchange.toolCount === null;
  const lastCalls = parts.findLast((part) => part.calls);
  const elsewhere = partial && (
    <p className="note">
      {listed
        ? "This turn may hold more tool calls than are listed here. "
        : "This turn may hold tool calls that are not listed here. "}
      <Press className="ref" onClick={on.trace}>
        Open trace
      </Press>
    </p>
  );
  const here = laid?.here ?? null;
  const rests = Boolean(here) && here.message !== null;
  // The turn is known, the reply is not: the line stands where that reply
  // would, or before the first one there is.
  const lone = here && here.message === null ? here : null;
  const holder = lone
    ? parts.find((part) => messages[part.k]?.role === "agent")
    : null;
  const loneLine = lone && <Here here={lone} />;
  const asked = messages.some((one) => one.role === "user");
  const whole = last >= 0 && view.whole.has(last);
  const long =
    Boolean(said) &&
    !raw &&
    isOpen(last) &&
    (drawn[last]?.folds > 0 || (whole && said.text.length > LONG));
  // The match one is on stands in the source of a reply, not in what is read.
  const missed =
    find?.current !== null &&
    [...(find?.ranges ?? [])].some(
      ([k, ranges]) =>
        messages[k]?.role === "agent" &&
        !raw &&
        drawn[k] &&
        ranges.findIndex((one) => one.index === find.current) >= drawn[k].hits,
    );
  // Unless a tool's row says the same.
  const { failure } = exchange;
  const failed =
    failure !== null &&
    !(
      failure &&
      calls?.some((one) => (one.error || one.result || "").includes(failure))
    );
  const steps = !listed && (
    <>
      {elsewhere || (
        <LoadedCalls
          exchange={exchange}
          calls={calls}
          state={callsState}
          over={laid}
          view={view}
          rests={rests}
          onCalls={on.calls}
        />
      )}
      {failed && <OwnStep said={failure || null} />}
    </>
  );
  // They stand after the last thing the user said.
  const afterUser = messages.findLastIndex((one) => one.role === "user");
  return (
    <div
      className={`turn${home ? " at" : ""}${soft ? " soft" : ""}`}
      id={`turn-${n}`}
      data-x={n}
      data-testid="session-trace"
      data-trace-id={traceId}
      data-trace-index={index}
      data-selected={current ? "true" : "false"}
      tabIndex={-1}
      role="group"
      aria-labelledby={`turn-${n}-name`}
    >
      <h3 className="sr" id={`turn-${n}-name`}>
        {turnName(turn, model.of, over)}
      </h3>
      {/* Hidden from the eye, for it stands in the tooltip and is copied with
          one press; what reads the page finds it. */}
      <span className="sr" data-testid="session-trace-id" aria-hidden="true">
        {traceId}
      </span>
      {before && at && at - before > GAP && (
        <p className="later">{later(at - before)}</p>
      )}
      {/* What was laid over the turn says this as well; until then the line
          stands here, so that nothing moves when it comes. */}
      {(laid?.above || omitted > 0) && (
        <p className="later">
          {laid?.above ??
            `${count(omitted, shares ? "message" : "turn")} before this ${omitted > 1 ? "are" : "is"} not shown here.`}
        </p>
      )}
      <TurnHead
        turn={turn}
        current={current}
        now={missed}
        foldable={open && !raw && !home && said?.text.length > 200}
        onFold={on.fold}
        link={on.link}
        onOpenTrace={on.trace}
      />
      {afterUser < 0 && steps}
      {parts.map((part) => {
        const { k, calls: own, from } = part;
        if (own) {
          const marks = new Map(
            own.map((_, at1) => [at1, over?.marks.get(from + at1) ?? NONE]),
          );
          const tools = own.filter((one) => one.kind !== "step");
          const names = [...failuresOf(tools).failed].map(
            (at1) => tools[at1].name,
          );
          const quoted =
            !soft && [...marks.values()].some((one) => quotesIn(one).length);
          // Steps alone are said in words, with nothing to open.
          const shown = callsOpen || quoted || rests || !tools.length;
          return (
            <React.Fragment key={`calls-${from}`}>
              {!rests && !quoted && tools.length > 0 && (
                <CallsLine
                  n={partial ? null : tools.length}
                  failed={names.length}
                  names={names}
                  open={shown}
                  onClick={() => on.calls(!shown)}
                />
              )}
              {shown && (
                <ToolList
                  calls={own}
                  marks={marks}
                  tight={rests}
                  rests={rests && here.message === from + own.length}
                  all={view.steps}
                  part={partial}
                  opened={view.tools}
                  onAll={view.showSteps}
                  onToggle={(at1) => view.toggle("tools", at1)}
                />
              )}
              {shown && part === lastCalls && elsewhere}
            </React.Fragment>
          );
        }
        const { role, text } = messages[k];
        const marks = over?.marks.get(k) ?? NONE;
        if (role === "user") {
          return (
            <React.Fragment key={k}>
              <UserWords
                turn={turn}
                k={k}
                marks={marks}
                soft={soft}
                find={find}
                raw={raw}
                view={view}
                onOpenTrace={on.trace}
              />
              {k === afterUser && steps}
            </React.Fragment>
          );
        }
        if (role === "other") {
          return <OtherWords key={k} text={text} marks={marks} />;
        }
        return (
          <React.Fragment key={k}>
            {part === holder && loneLine}
            <Reply
              turn={turn}
              k={k}
              over={over}
              soft={soft}
              open={isOpen(k)}
              raw={raw}
              find={find}
              view={view}
              prior={prior}
              onOpen={on.open}
              onDrawn={(next) =>
                setDrawn((was) =>
                  was[k]?.folds === next.folds && was[k]?.hits === next.hits
                    ? was
                    : { ...was, [k]: next },
                )
              }
              onOpenTrace={on.trace}
            />
          </React.Fragment>
        );
      })}
      {lone && !holder && loneLine}
      {!said && asked && !lone && (
        <p className="empty">No reply was recorded.</p>
      )}
      {!messages.length && <p className="empty">No messages in this trace</p>}
      <Foot
        long={long}
        whole={whole}
        words={said ? lengthOf(said.text) : ""}
        evals={exchange.evals}
        onWhole={() => view.toggle("whole", last)}
      />
    </div>
  );
}
Turn.propTypes = {
  turn: PropTypes.object.isRequired,
  open: PropTypes.bool,
  raw: PropTypes.bool,
  find: PropTypes.object,
  over: PropTypes.object,
  soft: PropTypes.bool,
  home: PropTypes.bool,
  prior: PropTypes.bool,
  current: PropTypes.bool,
  calls: PropTypes.array,
  callsState: PropTypes.string,
  callsOpen: PropTypes.bool,
  shares: PropTypes.bool,
  // {open, fold, calls, trace, link}: the same functions for its whole life.
  on: PropTypes.object.isRequired,
};

// A turn is drawn again only when something of it changed: what it needs of
// the others is the same object for as long as that does not (readConversation).
const DrawnTurn = React.memo(Turn);

/** One turn (TurnProps in screenTypes). */
export default function ReaderTurn({
  exchange,
  open,
  raw = false,
  find = null,
  over = null,
  soft = false,
  home = false,
  prior = false,
  current = false,
  calls = null,
  callsState,
  callsOpen = false,
  shares = false,
  onOpen,
  onCalls,
  onOpenTrace,
  onCopyLink,
}) {
  const { model } = useReader();
  const newest = useRef(null);
  newest.current = { onOpen, onCalls, onOpenTrace, onCopyLink };
  const canLink = Boolean(onCopyLink);
  const on = useMemo(
    () => ({
      open: () => newest.current.onOpen(true),
      fold: () => newest.current.onOpen(false),
      calls: (next) => newest.current.onCalls?.(next),
      trace: () => newest.current.onOpenTrace?.(),
      link: canLink ? () => newest.current.onCopyLink() : undefined,
    }),
    [canLink],
  );
  const turn = model.at(exchange.index);
  if (!turn) return null;
  return (
    <DrawnTurn
      turn={turn}
      open={open}
      raw={raw}
      find={find}
      over={over}
      soft={soft}
      home={home}
      prior={prior}
      current={current}
      calls={calls}
      callsState={callsState}
      callsOpen={callsOpen}
      shares={shares}
      on={on}
    />
  );
}
ReaderTurn.propTypes = {
  exchange: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  raw: PropTypes.bool,
  find: PropTypes.object,
  over: PropTypes.object,
  soft: PropTypes.bool,
  home: PropTypes.bool,
  prior: PropTypes.bool,
  current: PropTypes.bool,
  calls: PropTypes.array,
  callsState: PropTypes.oneOf(["loading", "failed", "toomany"]),
  callsOpen: PropTypes.bool,
  // Its trace holds other turns as well, as that of a recorded call does.
  shares: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onCalls: PropTypes.func,
  onOpenTrace: PropTypes.func,
  onCopyLink: PropTypes.func,
};

// ---- Turns that are not in the page yet ----

// The words of a turn that is not in the page yet, for the browser's search.
const TurnToFind = React.memo(function TurnToFind({ turn }) {
  const { act } = useReader();
  return (
    <Findable
      text={turn.exchange.messages.map((message) => message.text).join("\n")}
      onFound={() => act.go(turn.index)}
    />
  );
});
TurnToFind.propTypes = { turn: PropTypes.object.isRequired };

/** A run of turns that is not in the page yet: how many, and which quotes
 * wait in it. In one column, where the turns are not listed beside it, the
 * line also says how the conversation began (`first`). */
export function Run({ from, to, place, first = "", over = null, onShow }) {
  const { model } = useReader();
  const turns = model.turns.filter((turn) => turn.n >= from && turn.n <= to);
  const n = turns.length;
  const all = n <= MANY;
  // The words of a great many turns come after the first paint, for the
  // search has time and the opening has not.
  const [toFind, setToFind] = useState(all);
  useEffect(() => startTransition(() => setToFind(true)), []);
  const held = [
    ...new Set(turns.flatMap((turn) => lettersOf(over?.turns.get(turn.index)))),
  ].sort();
  const name = {
    before: count(n, "earlier turn"),
    between: `${count(n, "turn")} between`,
    after: count(n, "later turn"),
  }[place];
  let range = [from, to];
  if (!all) range = place === "before" ? [to - 19, to] : [from, from + 19];
  return (
    <div className="run" data-from={from} data-to={to}>
      <Fold className="folded" onClick={() => onShow(...range)}>
        <span className="line" dir="ltr">
          {name}
          {withQuotes(held)}
          {first && (
            <>
              {", from "}
              <bdi>{`“${first}”`}</bdi>
            </>
          )}
        </span>
        {!all && <span className="size">Show 20</span>}
      </Fold>
      {toFind && turns.map((turn) => <TurnToFind key={turn.n} turn={turn} />)}
    </div>
  );
}
Run.propTypes = {
  from: PropTypes.number.isRequired,
  to: PropTypes.number.isRequired,
  place: PropTypes.oneOf(["before", "between", "after"]).isRequired,
  first: PropTypes.string,
  over: PropTypes.object,
  onShow: PropTypes.func.isRequired,
};
