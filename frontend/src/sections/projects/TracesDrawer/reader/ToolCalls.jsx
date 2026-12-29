import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import { callsWords, failuresOf, quotesIn } from "./conversationModel";
import { Fold, MarkedText, Press } from "./ReaderParts";
import { count } from "./readerText";
import { dot } from "./words";

// The tool calls of a turn: one line that says how many there were and what
// failed, and once it is opened a joined list, a row for each call. A step of
// the agent itself is no tool: what became of it stands under the list, in
// words.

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
const firstLine = (value) =>
  flat(value || "")
    .trim()
    .split("\n")[0];
const failureOf = (call) => firstLine(call.error || call.result);

const NONE = [];

function ToolRow({ call, later, proof, open, marks, times = 1, onToggle }) {
  const result = [call.error, call.result].filter(Boolean).join("\n");
  let got = firstLine(call.result) || "Nothing returned";
  if (call.failed) {
    got = later
      ? "Failed, worked later"
      : `Failed${times > 1 ? ` ${times} times` : ""}: ${failureOf(call) || "no reason given"}`;
  }
  const kind = `tool${call.failed && !later ? " bad" : ""}${proof ? " proof" : ""}`;
  return (
    <div className={kind}>
      <Press className="head" aria-expanded={open} onClick={onToggle}>
        <Iconify
          icon="solar:toolbox-linear"
          width={14}
          className="iconify kind"
        />
        <span className="sr">Tool: </span>
        <code>{call.name || "tool"}</code>
        <span className="args">{flat(call.input || "")}</span>
        <span className="got">{got}</span>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={12}
          className="iconify chevron"
        />
      </Press>
      {open && (
        <div className="io">
          {call.input && (
            <>
              <p>Input</p>
              {/* Its own scroll is reached with the keyboard. */}
              <pre tabIndex={0}>
                <MarkedText text={pretty(call.input)} marks={marks} />
              </pre>
            </>
          )}
          <p>Result</p>
          <pre tabIndex={0}>
            <MarkedText
              text={pretty(result) || "Nothing returned"}
              marks={marks}
            />
          </pre>
        </div>
      )}
    </div>
  );
}
ToolRow.propTypes = {
  call: PropTypes.object.isRequired,
  // It failed, and the same call worked later in the turn.
  later: PropTypes.bool,
  // What the reply after it rests on.
  proof: PropTypes.bool,
  open: PropTypes.bool,
  marks: PropTypes.array,
  // How often this tool failed for this reason, said by one row for all.
  times: PropTypes.number,
  onToggle: PropTypes.func.isRequired,
};

const RUN = /^(turn|agent|chain|conversation)$/;
/** What became of a step of the agent itself, or of the run. `said` is null
 * where only that it failed is known, and not whether it gave a reason. */
export function OwnStep({ name = "", failed = true, said, marks = NONE }) {
  const who = !name || RUN.test(name) ? "The run" : `The step ${name}`;
  const became = `${who} ${failed ? "failed" : "returned"}`;
  const got = dot(flat(said || "").trim() || "no reason given");
  return (
    <p className={`own${failed ? " bad" : ""}`} dir="auto">
      {failed && <Iconify icon="solar:danger-triangle-linear" width={14} />}
      <span>
        <MarkedText
          text={said === null ? `${became}.` : `${became}: ${got}`}
          marks={marks}
        />
      </span>
    </p>
  );
}
OwnStep.propTypes = {
  name: PropTypes.string,
  failed: PropTypes.bool,
  said: PropTypes.string,
  marks: PropTypes.array,
};

// A long list keeps its last two, in a turn nothing is said of its first three
// as well, and every one that failed for good or is quoted.
const MOST = { said: 4, else: 9 };

// The same tool that failed again and again for the same reason says so in one
// row, that of the last time: how often, by place.
const kindOf = (call) => `${call.name}\n${failureOf(call)}`;
function repeatedFailures(calls, failed) {
  const groups = new Map();
  [...failed].forEach((k) => {
    const key = kindOf(calls[k]);
    groups.set(key, [...(groups.get(key) ?? []), k]);
  });
  const times = new Map();
  groups.forEach((group) => {
    group.forEach((k) => times.set(k, 0));
    times.set(group.at(-1), group.length);
  });
  return times;
}

function rowsOf(calls, { tight, proof, times, isQuoted }) {
  const N = calls.length;
  const each = calls.map((_, k) => [k]);
  if (N <= (tight ? MOST.said : MOST.else)) return each;
  const must = (k) => k === N - 1 || k === proof || isQuoted(k);
  const stays = calls.map(
    (_, k) => must(k) || k === N - 2 || (!tight && k < 3) || times.get(k) > 0,
  );
  const runs = () => {
    const out = [];
    for (let a = 0; a < N; a += 1) {
      let b = a;
      if (!stays[a]) while (b + 1 < N && !stays[b + 1]) b += 1;
      out.push(each.slice(a, b + 1).flat());
      a = b;
    }
    return out;
  };
  let out = runs();
  // Above the reply that something is said of the question stays on the
  // screen: of many failures the earliest are folded with the others, whose
  // row says how many failed.
  for (let k = 0; tight && k < N && out.length > MOST.said; k += 1) {
    if (stays[k] && !must(k)) {
      stays[k] = false;
      out = runs();
    }
  }
  return out;
}

/**
 * The calls of one turn as a list. `marks` are by place among `calls`. `all`
 * shows a row for each; `opened` holds the places of those whose input and
 * result are read; `tight` keeps the list short, `rests`: the reply after it
 * rests on its last result.
 */
export function ToolList({
  calls,
  marks,
  tight = false,
  rests = false,
  all = false,
  part = false,
  opened,
  onAll,
  onToggle,
}) {
  const tools = useMemo(
    () =>
      calls
        .map((call, k) => ({ call, k }))
        .filter(({ call }) => call.kind !== "step"),
    [calls],
  );
  const own = calls
    .map((call, k) => ({ call, k }))
    .filter(({ call }) => call.kind === "step");
  const list = useMemo(() => tools.map(({ call }) => call), [tools]);
  const { failed, later } = useMemo(() => failuresOf(list), [list]);
  const marksAt = (at) => marks?.get(tools[at].k) ?? NONE;
  const isQuoted = (at) => quotesIn(marksAt(at)).length > 0;
  // The last call that gave a result, a failed one only where none did: reply
  // and result are read as a pair.
  let proof = -1;
  if (rests && list.length) {
    proof = list.findLastIndex((call) => !call.failed);
    if (proof < 0) proof = list.length - 1;
  }
  const times = repeatedFailures(list, failed);
  const rows = all
    ? list.map((_, k) => [k])
    : rowsOf(list, { tight, proof, times, isQuoted });
  // Only where the others of its kind are folded away.
  const folded = rows.some((run) => run.length > 1);
  // The kinds of failure a row of its own counts: a fold leaves them to it.
  const told = new Set(
    rows
      .filter(([k, next]) => next === undefined && times.get(k) > 1)
      .map(([k]) => kindOf(list[k])),
  );
  const names = [...failed].map((k) => list[k].name);
  const toldFailures = list
    .filter((call) => call.failed)
    .map((call) => failureOf(call));
  return (
    <>
      {list.length > 0 && (
        <div
          className="tools"
          role="group"
          aria-label={callsWords(part ? null : list.length, failed.size, names)}
        >
          {rows.map((run) => {
            const [k] = run;
            if (run.length === 1) {
              return (
                <ToolRow
                  key={k}
                  call={list[k]}
                  later={later.has(k)}
                  proof={k === proof}
                  marks={marksAt(k)}
                  open={opened.has(k) !== isQuoted(k)}
                  times={folded ? times.get(k) : 1}
                  onToggle={() => onToggle(k)}
                />
              );
            }
            const again = run.filter((at) => later.has(at)).length;
            const failures = run.filter((at) => failed.has(at));
            const bad = failures.filter(
              (at) => !told.has(kindOf(list[at])),
            ).length;
            const how = [
              count(run.length, "more call"),
              bad && `${bad} failed`,
              again && `${again} failed and worked later`,
              !again && !failures.length && "none failed",
            ].filter(Boolean);
            return (
              <Fold key={k} onClick={onAll}>
                {how.join(", ")}
              </Fold>
            );
          })}
        </div>
      )}
      {own
        // Unless a tool's row says the same.
        .filter(
          ({ call }) => !call.failed || !toldFailures.includes(failureOf(call)),
        )
        .map(({ call, k }) => (
          <OwnStep
            key={k}
            name={call.name}
            failed={call.failed}
            said={(call.failed && call.error) || call.result}
            marks={marks?.get(k) ?? NONE}
          />
        ))}
    </>
  );
}
ToolList.propTypes = {
  calls: PropTypes.array.isRequired,
  marks: PropTypes.instanceOf(Map),
  tight: PropTypes.bool,
  rests: PropTypes.bool,
  all: PropTypes.bool,
  // The turn may hold more calls than these: how many is not known.
  part: PropTypes.bool,
  opened: PropTypes.instanceOf(Set).isRequired,
  onAll: PropTypes.func.isRequired,
  onToggle: PropTypes.func.isRequired,
};

/** The one line all calls are folded to. */
export function CallsLine({ n, failed, names, open, ...props }) {
  return (
    <Fold className="folded calls" open={open} {...props}>
      <span className={`line${failed ? " bad" : ""}`}>
        <Iconify icon="solar:toolbox-linear" width={14} />
        {callsWords(n, failed ?? 0, names)}
      </span>
    </Fold>
  );
}
CallsLine.propTypes = {
  // null: how many there are is not known.
  n: PropTypes.number,
  failed: PropTypes.number,
  names: PropTypes.array,
  open: PropTypes.bool,
};
