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
import { Tooltip } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import { MarkdownBody } from "src/sections/common/SafeMarkdown/SafeMarkdown";
import { FOLD, LETTER, lineOf, passages, rehypeReader } from "./readerMarks";
import {
  brokeNotes,
  checkedWords,
  isBrief,
  MANY,
  marksOf,
  namedLines,
  pastedCode,
  quoted,
  reasonOf,
  repeatOf,
  turnName,
} from "./conversationModel";
import { hideFolded, useReader } from "./readerContext";
import {
  Findable,
  Fold,
  InObserve,
  Letter,
  MarkedText,
  Press,
  ToTurn,
} from "./ReaderParts";
import {
  asJson,
  count,
  grouped,
  lengthOf,
  plain,
  shapeOf,
  tidy,
} from "./readerText";
import {
  clock,
  dayOf,
  dot,
  inWords,
  later,
  moment,
  sameDay,
  WHO,
} from "./words";
import {
  BrokeBy,
  BrokeWords,
  ItBrokeHere,
  NothingBroke,
} from "../reading/ReadingVerdict";
import { useVerdict } from "../reading/verdictContext";

// One turn of the conversation: what the user said in a bubble at the right,
// the agent's tool calls as one joined list, its reply as plain text at the
// left, and "Broke here" above the reply that broke.

const PAUSE = 5 * 60000;
const GAP = 30 * 60000;
const LONG = 1500;
const NONE = new Set();

// ---- What the user said ----

// The number of a turn stands beside what the user said, so the eye does not
// cross the column for it. Its time shows only after a pause of five minutes
// or on another day; else on hover and focus, without taking room. One column
// has no room for it beside the number: there the number's tooltip has it.
function Numbered({ x }) {
  const { model, wide } = useReader();
  const before = model.turns[x.n - 2]?.at;
  const other = x.at && before && !sameDay(before, x.at);
  const stands = other || (x.at && before && x.at - before >= PAUSE);
  const full = x.at ? moment(x.at) : "";
  return (
    <p className="no" aria-hidden="true">
      {x.at && (stands || wide) && (
        <Tooltip title={full} arrow>
          <time
            dateTime={x.at.toISOString()}
            className={stands ? undefined : "quiet"}
          >
            {`${other ? `${dayOf(x.at)}, ` : ""}${clock(x.at)}`}
          </time>
        </Tooltip>
      )}
      <Tooltip title={stands || wide ? "" : full} arrow>
        <b>{x.no}</b>
      </Tooltip>
    </p>
  );
}
Numbered.propTypes = { x: PropTypes.object.isRequired };

// The server sends the beginning of a very long message: what opens it says
// so, and so does its end.
const opensAll = (message, all) =>
  message.cut ? `First ${grouped(message.cut)} characters` : all;
function CutNote({ message }) {
  return message.cut ? (
    <p className="note">
      {`The first ${grouped(message.cut)} characters are shown. `}
      <InObserve />
    </p>
  ) : null;
}
CutNote.propTypes = { message: PropTypes.object.isRequired };

// A long message is cut by the height it is drawn in, not by its letters:
// another script is wider. How many lines it may have is decided where the
// room is known (useReaderPlace), which writes `data-cut` on it and shows the
// part that matters: the words the reading quotes, else its end, where one
// asks. Its first line then stands above that part.
function UserWords({ message, x, first, whole }) {
  const { model, act } = useReader();
  const text = message.text.trim();
  const marks = useMemo(() => marksOf(model, message), [model, message]);
  const code = useMemo(() => pastedCode(model, text), [model, text]);
  const rows = text.split("\n").length;
  return (
    <div className="ask" data-m={message.index} data-whole={whole ? "" : null}>
      <span className="sr">User: </span>
      <div className="say">
        {first && <Numbered x={x} />}
        {text ? (
          <div
            className="bub"
            dir="auto"
            lang={model.lang || undefined}
            // Drawn by the sheet, so the words stand in the page once.
            data-first={text.slice(0, 160).split("\n")[0]}
          >
            <div className="win" dir="auto">
              <MarkedText text={text} marks={marks} code={code} />
            </div>
          </div>
        ) : (
          <p className="empty">No words in this message</p>
        )}
      </div>
      {text && (
        <Fold open={whole} onClick={() => act.toggleWhole(message)}>
          <span>
            {whole
              ? "Fold"
              : opensAll(
                  message,
                  `All ${rows > 10 ? count(rows, "line") : lengthOf(text)}`,
                )}
            <span className="hides" />
          </span>
        </Fold>
      )}
      {whole && <CutNote message={message} />}
    </div>
  );
}
UserWords.propTypes = {
  message: PropTypes.object.isRequired,
  x: PropTypes.object.isRequired,
  first: PropTypes.bool,
  whole: PropTypes.bool,
};

// A third person on a recorded call is neither of the two: what they said
// stands between the others under a name of its own.
function OtherWords({ message }) {
  const { model } = useReader();
  const marks = useMemo(() => marksOf(model, message), [model, message]);
  return (
    <p className="own" data-m={message.index} dir="auto">
      <MarkedText text={`${WHO.other}: ${message.text.trim()}`} marks={marks} />
    </p>
  );
}
OtherWords.propTypes = { message: PropTypes.object.isRequired };

// ---- Tool calls ----

const flat = (value) => {
  try {
    const read = JSON.parse(value);
    if (typeof read !== "object" || !read) return String(read);
    return Object.entries(read)
      .map(
        ([key, one]) =>
          `${key} ${typeof one === "object" ? JSON.stringify(one) : one}`,
      )
      .join(", ");
  } catch {
    return value;
  }
};
const pretty = (value) => {
  try {
    return JSON.stringify(JSON.parse(value), null, 2);
  } catch {
    return value;
  }
};
const failureOf = ({ tool }) =>
  flat(tool?.error || tool?.result || "")
    .trim()
    .split("\n")[0];
const resultOf = ({ tool }) =>
  flat(tool?.result || "")
    .trim()
    .split("\n")[0] || "Nothing returned";

function ToolRow({ message, proof, open, times = 1 }) {
  const { model, act } = useReader();
  const { tool, bad } = message;
  const marks = useMemo(() => marksOf(model, message), [model, message]);
  const result = [tool?.error, tool?.result].filter(Boolean).join("\n");
  let got = resultOf(message);
  if (bad) {
    got = message.later
      ? "Failed, worked later"
      : `Failed${times > 1 ? ` ${times} times` : ""}: ${failureOf(message) || "no reason given"}`;
  }
  const kind = `tool${bad && !message.later ? " bad" : ""}${proof ? " proof" : ""}`;
  return (
    <div className={kind} data-m={message.index}>
      <Press
        className="head"
        aria-expanded={open}
        onClick={() => act.toggleTool(message)}
      >
        <Iconify
          icon="solar:toolbox-linear"
          width={14}
          className="iconify kind"
        />
        <span className="sr">Tool: </span>
        <code>{tool?.name || "tool"}</code>
        <span className="args">{flat(tool?.input || "")}</span>
        <span className="got">{got}</span>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={12}
          className="iconify chevron"
        />
      </Press>
      {open && (
        <div className="io">
          {tool?.input && (
            <>
              <p>Input</p>
              {/* Its own scroll is reached with the keyboard. */}
              <pre tabIndex={0}>
                <MarkedText text={pretty(tool.input)} marks={marks} />
              </pre>
            </>
          )}
          <p>Result</p>
          <pre tabIndex={0}>
            <MarkedText text={pretty(result)} marks={marks} />
          </pre>
        </div>
      )}
    </div>
  );
}
ToolRow.propTypes = {
  message: PropTypes.object.isRequired,
  proof: PropTypes.bool,
  open: PropTypes.bool,
  // How often this tool failed for this reason, said by one row for all.
  times: PropTypes.number,
};

// A step of the agent itself is no tool: what became of it stands under the
// list, in words.
const RUN = /^(turn|agent|chain|conversation)$/;
function OwnStep({ message }) {
  const { model } = useReader();
  const marks = useMemo(() => marksOf(model, message), [model, message]);
  const { tool, own, bad } = message;
  const who = RUN.test(own)
    ? "The run itself"
    : `The step ${tool.name} (${own})`;
  const got = flat((bad ? tool.error : "") || tool.result || "").trim();
  const said = dot(got || (bad ? "no reason given" : "nothing"));
  return (
    <p className="own" data-m={message.index} dir="auto">
      <MarkedText
        text={`${who} ${bad ? "failed" : "returned"}: ${said}`}
        marks={marks}
      />
    </p>
  );
}
OwnStep.propTypes = { message: PropTypes.object.isRequired };

// Where a turn is folded, more than two calls are one line. Where it is open,
// a long list keeps its last two, in a turn without a break its first three
// as well, and every one that failed for good or is quoted. In the turn that
// broke that makes at most so many rows.
const MOST = { broke: 4, else: 9 };
const failedForGood = (message) => message.bad && !message.later;

// The same tool that failed again and again for the same reason says so in
// one row, that of the last time: how often, by message.
const kindOf = (message) => `${message.tool?.name}\n${failureOf(message)}`;
function repeatedFailures(tools) {
  const groups = new Map();
  tools.filter(failedForGood).forEach((message) => {
    const key = kindOf(message);
    groups.set(key, [...(groups.get(key) ?? []), message]);
  });
  const times = new Map();
  groups.forEach((group) => {
    group.forEach((message) => times.set(message, 0));
    times.set(group.at(-1), group.length);
  });
  return times;
}

function toolRows(model, tools, { broke, proof, times }) {
  const N = tools.length;
  if (N <= (broke ? MOST.broke : MOST.else)) return tools.map((m) => [m]);
  const must = (k) =>
    k === N - 1 || tools[k] === proof || quoted(model, tools[k]);
  const stays = tools.map(
    (message, k) =>
      must(k) || k === N - 2 || (!broke && k < 3) || times.get(message) > 0,
  );
  const runs = () => {
    const out = [];
    for (let a = 0; a < N; a += 1) {
      let b = a;
      if (!stays[a]) while (b + 1 < N && !stays[b + 1]) b += 1;
      out.push(tools.slice(a, b + 1));
      a = b;
    }
    return out;
  };
  let out = runs();
  // Before the break the question stays on the screen: of many failures the
  // earliest are folded with the others, whose row says how many failed.
  for (let k = 0; broke && k < N && out.length > MOST.broke; k += 1) {
    if (stays[k] && !must(k)) {
      stays[k] = false;
      out = runs();
    }
  }
  return out;
}

function ToolCalls({ messages, x, open, all, opened }) {
  const { model, act } = useReader();
  const tools = messages.filter((message) => !message.own);
  const own = messages.filter((message) => message.own);
  const failed = tools.filter((m) => m.bad && !m.later).length;
  const name = `${count(tools.length, "tool call")}${failed ? `, ${failed} failed` : ""}`;
  if (!open && !all && tools.length > 2) {
    return (
      <Fold className="folded calls" onClick={() => act.showSteps(x.n)}>
        <span className="line">
          {name}
          {own.some((message) => message.bad) && ", the run failed"}
        </span>
      </Fold>
    );
  }
  // The proof: the last call before the broken reply that gave a result, a
  // failed one only where none did. Reply and result are read as a pair.
  const before =
    model.broken && messages.at(-1).index === model.broken.index - 1;
  const proof = before
    ? tools.filter((message) => !message.bad).at(-1) || tools.at(-1)
    : null;
  const times = repeatedFailures(tools);
  const rows = all
    ? tools.map((message) => [message])
    : toolRows(model, tools, { broke: x.n === model.brokeAt, proof, times });
  // Only where the others of its kind are folded away.
  const folds = rows.some((run) => run.length > 1);
  // The kinds of failure a row of its own counts: a fold leaves them to it.
  const told = new Set(
    rows
      .filter(([message, next]) => !next && times.get(message) > 1)
      .map(([message]) => kindOf(message)),
  );
  const isOpen = (message) =>
    opened.has(message.index) !== quoted(model, message);
  return (
    <>
      {tools.length > 0 && (
        <div className="tools" role="group" aria-label={name}>
          {rows.map((run) => {
            if (run.length === 1) {
              const [message] = run;
              return (
                <ToolRow
                  key={message.index}
                  message={message}
                  proof={message === proof}
                  open={isOpen(message)}
                  times={folds ? times.get(message) : 1}
                />
              );
            }
            const again = run.filter((message) => message.later).length;
            const failures = run.filter(failedForGood);
            const bad = failures.filter((m) => !told.has(kindOf(m))).length;
            const how = [
              count(run.length, "more call"),
              bad && `${bad} failed`,
              again && `${again} failed and worked later`,
              !again && !failures.length && "none failed",
            ].filter(Boolean);
            return (
              <Fold key={run[0].index} onClick={() => act.showSteps(x.n)}>
                {how.join(", ")}
              </Fold>
            );
          })}
        </div>
      )}
      {own.map((message) => (
        <OwnStep key={message.index} message={message} />
      ))}
    </>
  );
}
ToolCalls.propTypes = {
  messages: PropTypes.array.isRequired,
  x: PropTypes.object.isRequired,
  open: PropTypes.bool,
  all: PropTypes.bool,
  opened: PropTypes.instanceOf(Set),
};

// ---- What the agent said ----

// What the page found by comparing the words itself. It is the one thing
// here somebody checked, and it says so.
function Checked({ message }) {
  const { model } = useReader();
  const found = repeatOf(model, message);
  if (!found) return null;
  return (
    <p className="cmp ok">
      <Iconify icon="solar:check-linear" width={14} />
      <span dir="ltr">
        {checkedWords(found)}
        <ToTurn n={found.of} end="." />
      </span>
    </p>
  );
}
Checked.propTypes = { message: PropTypes.object.isRequired };

// What the page counted of the claim: the two numbers, what was asked for in
// the user's own words, which lead there. Where they speak against the claim
// that stands with what does not fit.
function Counted() {
  const { model, act } = useReader();
  const { counted } = model;
  if (!counted?.bears) return null;
  const { text, rest, q, id } = counted;
  const go = (event) => act.toWords(id, { mouse: event.detail > 0 });
  return (
    <p className="cmp ok">
      <Iconify icon="solar:check-linear" width={14} />
      <span dir="ltr">
        {`Checked: ${text}`}
        {rest ? " " : ", the user asked for "}
        {rest ? (
          <Press className="ref" data-v={id} onClick={go}>
            the user asked for
          </Press>
        ) : (
          <span className="glue">
            <Press className="ref" data-v={id} onClick={go}>
              <bdi>{`“${tidy(q)}”`}</bdi>
            </Press>
            .
          </span>
        )}
        {rest}
      </span>
    </p>
  );
}

// The reply holds none of the quoted words: the way to those there are comes
// first, the agent's before the user's.
function NoneQuoted({ back, first }) {
  const { model } = useReader();
  let words = "The reading quotes no words of this reply.";
  let to = null;
  if (back) {
    words = `${words} Marked is what the user repeats in `;
    to = <ToTurn n={back.x} at="ask" end="." />;
  } else if (first?.msg.role === "agent") {
    words = "The agent's words that the reading quotes are in ";
    to = <ToTurn n={first.msg.x} end="." />;
  } else if (first?.msg.x === model.brokeAt) {
    words = "The reading quotes no words of this reply, but of what was asked.";
  } else if (first) {
    words = "The reading quotes no words of this reply, but of ";
    to = <ToTurn n={first.msg.x} at="ask" end="." />;
  }
  return (
    <p className="cmp">
      {words}
      {to}
    </p>
  );
}
NoneQuoted.propTypes = { back: PropTypes.object, first: PropTypes.object };

function BrokeHere({ message = null }) {
  const { model } = useReader();
  const notes = brokeNotes(model, message, useVerdict());
  const { lost, none, back, first, red } = notes;
  const reason = model.mute ? "the agent did not answer" : reasonOf(model);
  return (
    <div className={`here${red ? "" : " off"}`}>
      <h4 className="what">
        <Iconify icon="solar:danger-circle-linear" width={16} />
        <span dir="ltr">
          <BrokeWords reason={reason} />
        </span>
      </h4>
      <NothingBroke />
      {message && <Checked message={message} />}
      {message && <Counted />}
      {lost.length > 0 && (
        <p className="cmp ok">
          {`The words the reading quotes of this reply, ${lost.length > 1 ? "quotes" : "quote"} ${inWords(lost)}, are not in it.`}
        </p>
      )}
      {none && <NoneQuoted back={back} first={first} />}
    </div>
  );
}
BrokeHere.propTypes = { message: PropTypes.object };

const FoldsContext = createContext(null);

// The two elements marking and folding put into a message.
function MarkLetter({ "data-v": n, "data-red": red }) {
  const { model } = useReader();
  const v = model.ev.find((one) => one.n === n);
  return v ? <Letter v={v} to="claim" red={red !== undefined} /> : null;
}
MarkLetter.propTypes = {
  "data-v": PropTypes.string,
  "data-red": PropTypes.string,
};

function FoldedBlocks({
  "data-key": key,
  "data-label": label,
  "data-in": place,
}) {
  const openFold = useContext(FoldsContext);
  const kind = { code: "more lines", "": "more tuck" }[place] ?? "more";
  const fold = (
    <Fold className={kind} onClick={() => openFold(key)}>
      {label}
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

function ReplyWords({ message, x, whole, raw, folds, onFolds }) {
  const { model, act } = useReader();
  const ref = useRef(null);
  const marks = useMemo(() => marksOf(model, message), [model, message]);
  const made = useRef(0);
  const text = message.text.trim();
  // A reply that is one piece of JSON is data, not prose.
  const shown = useMemo(() => {
    const data = asJson(text);
    return data ? `\`\`\`json\n${data}\n\`\`\`` : text;
  }, [text]);
  const plugins = useMemo(
    () => [
      rehypeReader({
        marks,
        whole,
        open: folds ?? NONE,
        named: (lines) => namedLines(model, message, lines),
        // The last reply of a conversation that was mended after all: its
        // first part, as much as one glance needs.
        glance: model.mended && x.n === model.turns.length && !message.broke,
        onFolds: (n) => {
          made.current = n;
        },
      }),
    ],
    [model, message, marks, whole, folds, x.n],
  );
  useLayoutEffect(() => {
    hideFolded(ref.current);
    onFolds(raw ? 0 : made.current);
  });
  if (raw) {
    return (
      <pre
        className="raw"
        dir="auto"
        lang={model.lang || undefined}
        aria-label="The reply as written"
      >
        <MarkedText text={message.text} marks={marks} />
      </pre>
    );
  }
  return (
    <FoldsContext.Provider value={(key) => act.openFold(message, key)}>
      <div ref={ref}>
        <MarkdownBody
          size="reading"
          text={shown}
          lang={model.lang || undefined}
          plugins={plugins}
          extra={EXTRA}
        />
      </div>
    </FoldsContext.Provider>
  );
}
ReplyWords.propTypes = {
  message: PropTypes.object.isRequired,
  x: PropTypes.object.isRequired,
  whole: PropTypes.bool,
  raw: PropTypes.bool,
  folds: PropTypes.instanceOf(Set),
  onFolds: PropTypes.func.isRequired,
};

// A folded reply: the passages the reading quotes, the first lines of the
// answer to the user's objection, or one line with its first words.
function FoldedReply({ message, x }) {
  const { model, act } = useReader();
  const marks = useMemo(() => marksOf(model, message), [model, message]);
  const text = message.text.trim();
  const shape = useMemo(() => shapeOf(text), [text]);
  const lang = model.lang || undefined;
  const open = () => act.openReply(x.n);
  const button = (
    <Fold onClick={open}>{opensAll(message, `Whole reply, ${shape}`)}</Fold>
  );
  let body;
  if (quoted(model, message)) {
    body = (
      <>
        <span className="sr">Agent, in part: </span>
        <div className="around" lang={lang}>
          {passages(
            text,
            marks.filter((mark) => !mark.door),
          ).map((passage) => (
            <p key={passage} dir="auto">
              <MarkedText text={passage} marks={marks} />
            </p>
          ))}
        </div>
        {button}
      </>
    );
  } else if (x.n === model.answer) {
    body = (
      <>
        <span className="sr">Agent, in part: </span>
        <p className="some" dir="auto" lang={lang}>
          {plain(text).slice(0, 700)}
        </p>
        {button}
      </>
    );
  } else {
    body = (
      <Fold
        className={`folded${x.n === model.home - 1 ? " prior" : ""}`}
        onClick={open}
      >
        <span className="sr">Agent, folded: </span>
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
      <Findable text={text} onFound={open} />
    </>
  );
}
FoldedReply.propTypes = {
  message: PropTypes.object.isRequired,
  x: PropTypes.object.isRequired,
};

function Reply({ message, x, open, onFolds, ...view }) {
  const { model } = useReader();
  const text = message.text.trim();
  return (
    <div
      className={`reply${open ? " open" : ""}${message.broke ? " broke" : ""}`}
      data-m={message.index}
    >
      <BrokeBy message={message} x={x} />
      {message === model.broken ? (
        <BrokeHere message={message} />
      ) : (
        <Checked message={message} />
      )}
      {!text && (
        <p className="empty">
          <span className="sr">Agent: </span>
          The agent sent no words
        </p>
      )}
      {text && !open && <FoldedReply message={message} x={x} />}
      {text && open && (
        <>
          <span className="sr">Agent: </span>
          <ReplyWords message={message} x={x} onFolds={onFolds} {...view} />
          <CutNote message={message} />
        </>
      )}
    </div>
  );
}
Reply.propTypes = {
  message: PropTypes.object.isRequired,
  x: PropTypes.object.isRequired,
  open: PropTypes.bool,
  onFolds: PropTypes.func.isRequired,
};

// Under a reply that is open: the way to the rest of it, how long the turn
// took, and what one can do with it.
function Foot({ x, said, long, whole, raw }) {
  const { model, act } = useReader();
  return (
    <div className="foot">
      {long && (
        <Fold open={whole} onClick={() => act.toggleWhole(said)}>
          {whole
            ? "Fold the reply"
            : opensAll(said, `Whole reply, ${lengthOf(said.text)}`)}
        </Fold>
      )}
      {!long && x.n !== model.home && said?.text.length > 200 && (
        <Fold open onClick={() => act.closeReply(x.n)}>
          Fold the reply
        </Fold>
      )}
      <ItBrokeHere x={x} />
      {model.turns.length > 1 && x.latency > 0 && (
        <span className="facts" dir="ltr">
          <span>{`${(x.latency / 1000).toFixed(1)} s`}</span>
        </span>
      )}
      <span className="acts">
        {said && (
          <Press
            className="text"
            aria-pressed={raw}
            onClick={() => act.toggleRaw(said)}
          >
            Raw
          </Press>
        )}
        {act.copyLink && (
          <Press
            className="text"
            aria-label={`Copy link to turn ${x.no}`}
            onClick={() => act.copyLink(x.no)}
          >
            Copy link
          </Press>
        )}
        {x.traceUrl && (
          <RouterLink className="text" to={x.traceUrl}>
            Open trace
          </RouterLink>
        )}
      </span>
    </div>
  );
}
Foot.propTypes = {
  x: PropTypes.object.isRequired,
  said: PropTypes.object,
  long: PropTypes.bool,
  whole: PropTypes.bool,
  raw: PropTypes.bool,
};

export function LeftOut({ message }) {
  return (
    <p className="note">
      {`${count(message.omitted_before, "turn")} not shown. `}
      <InObserve />
    </p>
  );
}
LeftOut.propTypes = { message: PropTypes.object.isRequired };

// Consecutive tool calls are one list.
function partsOf(x) {
  const parts = [];
  x.msgs.forEach((message) => {
    const last = parts.at(-1);
    if (message.role !== "tool") parts.push(message);
    else if (Array.isArray(last)) last.push(message);
    else parts.push([message]);
  });
  return parts;
}

/**
 * One turn. `view` holds what is open in it: `open` (its reply is read in
 * full), `steps` (every tool call), and by message `whole`, `raw`, `tools`
 * and `folds`. `begins`: it is the first of the conversation, and says when
 * that was. `after`: the turn before it stands in the page too.
 */
function Turn({ x, view, begins, after }) {
  const { model } = useReader();
  const verdict = useVerdict();
  const [folded, setFolded] = useState({});
  const parts = useMemo(() => partsOf(x), [x]);
  const broke = x.n === model.brokeAt;
  const before = model.turns[x.n - 2];
  const started = begins && (x.at || model.startedAt);
  const firstUser = x.msgs[0].role === "user" ? x.msgs[0] : null;
  const said = x.msgs.filter((message) => message.role === "agent").at(-1);
  const open = view.open.has(x.n);
  const isOpen = (message) => open || isBrief(model, message);
  // The turn is known, the reply is not: "Broke here" stands where that
  // reply would, or before the first one there is.
  const lone = broke && !model.broken;
  const holder = lone
    ? parts.find((part) => !Array.isArray(part) && part.role === "agent")
    : null;
  const foot = open || (said && x.n === model.home && isOpen(said));
  const whole = Boolean(said) && view.whole.has(said.index);
  const long =
    Boolean(said) &&
    (folded[said.index] > 0 || (whole && said.text.length > LONG));
  return (
    <div
      className={`turn${broke ? " broke" : ""}`}
      id={`turn-${x.n}`}
      data-x={x.n}
      tabIndex={-1}
      role="group"
      aria-labelledby={`turn-${x.n}-name`}
    >
      <h3 className="sr" id={`turn-${x.n}-name`}>
        {turnName(model, x, verdict)}
      </h3>
      {started && !before && (
        <p className="later">
          <Tooltip title={moment(started)} arrow>
            <time dateTime={started.toISOString()}>
              {`${dayOf(started)}, ${clock(started)}`}
            </time>
          </Tooltip>
        </p>
      )}
      {after && before?.at && x.at && x.at - before.at > GAP && (
        <p className="later">{later(x.at - before.at)}</p>
      )}
      {x.unseen && x.unseen !== before?.unseen && !model.unread && (
        <p className="later">
          {x.unseen === "late"
            ? "What follows came after the reading."
            : "The AI was not given what follows."}
        </p>
      )}
      {!firstUser && <Numbered x={x} />}
      {parts.map((part, k) => {
        if (Array.isArray(part)) {
          return (
            <React.Fragment key={part[0].index}>
              {k > 0 && part[0].omitted_before > 0 && (
                <LeftOut message={part[0]} />
              )}
              <ToolCalls
                messages={part}
                x={x}
                open={open}
                all={view.steps.has(x.n)}
                opened={view.tools}
              />
            </React.Fragment>
          );
        }
        const gap = k > 0 && part.omitted_before > 0 && (
          <LeftOut message={part} />
        );
        if (part.role === "user") {
          return (
            <React.Fragment key={part.index}>
              {gap}
              <UserWords
                message={part}
                x={x}
                first={part === firstUser}
                whole={view.whole.has(part.index)}
              />
            </React.Fragment>
          );
        }
        if (part.role === "other") {
          return (
            <React.Fragment key={part.index}>
              {gap}
              <OtherWords message={part} />
            </React.Fragment>
          );
        }
        return (
          <React.Fragment key={part.index}>
            {gap}
            {part === holder && <BrokeHere />}
            <Reply
              message={part}
              x={x}
              open={isOpen(part)}
              whole={view.whole.has(part.index)}
              raw={view.raw.has(part.index)}
              folds={view.folds.get(part.index)}
              onFolds={(n) =>
                setFolded((was) =>
                  (was[part.index] ?? 0) === n
                    ? was
                    : { ...was, [part.index]: n },
                )
              }
            />
          </React.Fragment>
        );
      })}
      {lone && !holder && <BrokeHere />}
      {x.msgs.some((m) => m.steps_unlisted && m.read !== "none") && (
        <p className="note">
          {"Any tool calls of this turn are not all listed here. "}
          <InObserve />
        </p>
      )}
      {foot && (
        <Foot
          x={x}
          said={said}
          long={long}
          whole={whole}
          raw={Boolean(said) && view.raw.has(said.index)}
        />
      )}
    </div>
  );
}
Turn.propTypes = {
  x: PropTypes.object.isRequired,
  view: PropTypes.object.isRequired,
  begins: PropTypes.bool,
  after: PropTypes.bool,
};

// What of the view is this turn's: a turn is drawn again only when that
// changed, so a long conversation stays quick.
const ownView = (x, view) =>
  [
    view.open.has(x.n),
    view.steps.has(x.n),
    ...x.msgs.map((message) =>
      [
        view.whole.has(message.index),
        view.raw.has(message.index),
        view.tools.has(message.index),
        [...(view.folds.get(message.index) ?? [])].join(),
      ].join(),
    ),
  ].join("|");

export default React.memo(
  Turn,
  (a, b) =>
    a.x === b.x &&
    a.begins === b.begins &&
    a.after === b.after &&
    (a.view === b.view || ownView(a.x, a.view) === ownView(b.x, b.view)),
);

// The words of a turn that is not in the page yet, for the browser's search.
const TurnToFind = React.memo(function TurnToFind({ x }) {
  const { act } = useReader();
  return (
    <Findable
      text={x.msgs.map((message) => message.text).join("\n")}
      onFound={() => act.go(x.n)}
    />
  );
});
TurnToFind.propTypes = { x: PropTypes.object.isRequired };

/** A run of turns that is not in the page yet: how many, and which quotes
 * wait in it. In one column, where the turns are not listed beside it, the
 * line also says how the conversation began. */
export function Run({ from, to, place, first = "" }) {
  const { model, act } = useReader();
  const turns = model.turns.slice(from - 1, to);
  const n = turns.length;
  const all = n <= MANY;
  // The words of a great many turns come after the first paint, for the
  // search has time and the opening has not.
  const [toFind, setToFind] = useState(all);
  useEffect(() => startTransition(() => setToFind(true)), []);
  const msgs = turns.flatMap((x) => x.msgs);
  const held = model.ev.filter((v) => v.msg && msgs.includes(v.msg));
  const name = {
    before: count(n, "earlier turn"),
    between: `${count(n, "turn")} between`,
    after: count(n, "later turn"),
  }[place];
  let range = [from, to];
  if (!all) range = place === "before" ? [to - 19, to] : [from, from + 19];
  return (
    <div className="run" data-from={from} data-to={to}>
      <Fold className="folded" onClick={() => act.showTurns(...range)}>
        <span className="line" dir="ltr">
          {name}
          {held.length > 0 &&
            `, with ${held.length > 1 ? "quotes" : "quote"} ${inWords(held.map((v) => v.n))}`}
          {first && (
            <>
              {", from "}
              <bdi>{`“${first}”`}</bdi>
            </>
          )}
        </span>
        {!all && <span className="size">Show 20</span>}
      </Fold>
      {toFind && turns.map((x) => <TurnToFind key={x.n} x={x} />)}
    </div>
  );
}
Run.propTypes = {
  from: PropTypes.number.isRequired,
  to: PropTypes.number.isRequired,
  place: PropTypes.oneOf(["before", "between", "after"]).isRequired,
  first: PropTypes.string,
};
