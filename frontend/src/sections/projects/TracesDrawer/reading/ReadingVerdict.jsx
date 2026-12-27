import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
} from "react";
import PropTypes from "prop-types";
import { ToggleButton, ToggleButtonGroup, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { useReader } from "../reader/readerContext";
import { Press, ToTurn } from "../reader/ReaderParts";
import { cap } from "../reader/words";
import { useVerdict, VerdictContext } from "./verdictContext";
import { isWrong, placed, pressed, RIGHT, WRONG } from "./verdictModel";
import {
  everyWord,
  hereWords,
  placeOf,
  readVerdict,
  stateParts,
  stateWords,
} from "./verdictWords";

// "Is this reading right?" One answers beside the line that says nobody has,
// with a press or with R and W, and the same press again takes it back. After
// "Wrong" one press more says what is right, where one reads it: at the
// reading's place that nothing broke, under any opened reply that it broke
// there. Nothing asks for it. Everybody sees who said what.

const typing = (el) =>
  /^(INPUT|TEXTAREA|SELECT)$/.test(el?.tagName) || el?.isContentEditable;

// R and W, for as long as the drawer is in front and no list or menu is open.
// Held down they answer once.
function useKeys(root, onWord) {
  const newest = useRef(null);
  newest.current = (event) => {
    const word = { r: RIGHT, w: WRONG }[event.key.toLowerCase()];
    if (!word || event.repeat) return;
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey)
      return;
    const box = root.current;
    const { target } = event;
    const inside = box?.contains(target);
    if (!inside && target !== document.body && !target.contains?.(box)) return;
    if (typing(target) || box.querySelector(".list")) return;
    if (!onWord(word)) return;
    event.preventDefault();
    event.stopPropagation();
  };
  useEffect(() => {
    const listener = (event) => newest.current(event);
    document.addEventListener("keydown", listener, true);
    return () => document.removeEventListener("keydown", listener, true);
  }, []);
}

/**
 * People's words for every part of the open conversation. `verdict` is what
 * useVerdicts gives, `say` tells a screen reader what one just did.
 */
export function VerdictProvider({ model, verdict, root, say, children }) {
  const read = useMemo(() => readVerdict(model, verdict), [model, verdict]);
  const now = useRef(null);
  now.current = { read, verdict, say };
  const answer = useCallback((word) => {
    const { read: was, verdict: to, say: tell } = now.current;
    to.say(word);
    tell(
      word
        ? stateWords({ ...word, mine: true }, was.broke)
        : "Your answer is taken back.",
    );
  }, []);
  useKeys(root, (word) => {
    if (!read.can) return false;
    answer(pressed(read.mine, word));
    return true;
  });
  const value = useMemo(() => ({ ...read, answer }), [read, answer]);
  return (
    <VerdictContext.Provider value={value}>{children}</VerdictContext.Provider>
  );
}
VerdictProvider.propTypes = {
  model: PropTypes.object.isRequired,
  verdict: PropTypes.object,
  root: PropTypes.object.isRequired,
  say: PropTypes.func.isRequired,
  children: PropTypes.node,
};

const ANSWERS = [
  [RIGHT, "R"],
  [WRONG, "W"],
];

/** Who says so, and the question: one line at every width and after every
 * answer, so nothing moves under the hand. */
export function VerdictLine({ id }) {
  const { list, newest, mine, broke, wrong, can, answer } = useVerdict();
  const [who, rest] = stateParts(newest, broke);
  const others = list.length - 1;
  return (
    <div className="review">
      <Tooltip
        arrow
        describeChild
        title={
          newest
            ? everyWord(list, broke).map((line) => <div key={line}>{line}</div>)
            : ""
        }
      >
        {/* Who else answered, and when, is written nowhere else, so the
            keyboard reaches it. */}
        <p
          className={`state${wrong ? " wrong" : ""}`}
          id={id}
          tabIndex={newest ? 0 : undefined}
        >
          {who && (
            <>
              <span className="sr">AI reading. </span>
              <bdi>{who}</bdi>
            </>
          )}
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
        <ToggleButtonGroup
          exclusive
          size="small"
          className="pair"
          aria-label="Is this reading right?"
          value={mine?.verdict ?? null}
          onChange={(_, next) =>
            answer(next && (next === RIGHT.verdict ? RIGHT : WRONG))
          }
        >
          {ANSWERS.map(([{ verdict }, key]) => (
            <Tooltip
              key={verdict}
              arrow
              describeChild
              title={
                mine?.verdict === verdict
                  ? `Take your answer back (${key})`
                  : `The reading is ${verdict} (${key})`
              }
            >
              <ToggleButton value={verdict} aria-keyshortcuts={key}>
                {cap(verdict)}
              </ToggleButton>
            </Tooltip>
          ))}
        </ToggleButtonGroup>
      )}
    </div>
  );
}
VerdictLine.propTypes = { id: PropTypes.string };

/** The heading at the reading's place: "Broke here", with the stored reason,
 * or why its red is quiet. */
export function BrokeWords({ reason = "" }) {
  const { model } = useReader();
  const verdict = useVerdict();
  const { newest, broke, wrong, quiet, at, by } = verdict;
  return (
    <>
      <strong>{hereWords(model, model.brokeAt, verdict)}</strong>
      {!wrong && reason && `: ${reason}`}
      {/* One's own answer stands at the button beside it. */}
      {quiet && !newest.mine && (
        <>
          {`. ${cap(by)}: `}
          {at === null ? (
            placeOf(newest, broke) || "wrong"
          ) : (
            <>
              {"broke in "}
              <ToTurn n={at} />
            </>
          )}
          .
        </>
      )}
    </>
  );
}
BrokeWords.propTypes = { reason: PropTypes.string };

// The part of the page that scrolls `el`: which one it is depends on the
// drawer's width and the window's height.
function scrollerOf(el) {
  let box = el.parentElement;
  while (box && !/auto|scroll/.test(getComputedStyle(box).overflowY)) {
    box = box.parentElement;
  }
  return box;
}

// One press more after "Wrong". What it adds above itself does not move it.
function Place({ place, on, children }) {
  const { mine, answer } = useVerdict();
  const ref = useRef(null);
  const from = useRef(null);
  useLayoutEffect(() => {
    if (from.current === null) return;
    const moved = ref.current.getBoundingClientRect().top - from.current;
    from.current = null;
    const box = moved && scrollerOf(ref.current);
    if (box) box.scrollTop += moved;
  });
  return (
    <Press
      ref={ref}
      className="text put"
      aria-pressed={on}
      onClick={() => {
        from.current = ref.current.getBoundingClientRect().top;
        answer(placed(mine, place));
      }}
    >
      {on && <Iconify icon="solar:check-linear" width={12} />}
      {children}
    </Press>
  );
}
Place.propTypes = {
  place: PropTypes.object.isRequired,
  on: PropTypes.bool,
  children: PropTypes.node,
};

/** At the reading's place: that nothing broke. */
export function NothingBroke() {
  const { mine, can } = useVerdict();
  if (!can || !isWrong(mine)) return null;
  return (
    <Place place={{ nothing_broke: true }} on={mine.nothing_broke}>
      Nothing broke
    </Place>
  );
}

/** Under an opened reply: that it broke there. Under the reading's own reply:
 * there, but for another reason. */
export function ItBrokeHere({ x }) {
  const { mine, can, places } = useVerdict();
  if (!can || !places || !isWrong(mine)) return null;
  if (!x.msgs.some((message) => message.role === "agent")) return null;
  return (
    <Place place={{ turn: x.no }} on={mine.turn === x.no}>
      It broke here
    </Place>
  );
}
ItBrokeHere.propTypes = { x: PropTypes.object.isRequired };

/** Above the reply a person named: that it broke there, and by whom. */
export function BrokeBy({ message, x }) {
  const { model } = useReader();
  const verdict = useVerdict();
  if (verdict.at !== x.n || x.n === model.brokeAt) return null;
  const last = x.msgs.filter((one) => one.role === "agent").at(-1);
  if (message !== last) return null;
  return (
    <div className="here said">
      <h4 className="what">
        <Iconify icon="solar:danger-circle-linear" width={16} />
        <strong>{hereWords(model, x.n, verdict)}</strong>
      </h4>
    </div>
  );
}
BrokeBy.propTypes = {
  message: PropTypes.object.isRequired,
  x: PropTypes.object.isRequired,
};

/** The same in the list of the turns, under its turn. */
export function BrokeByLine({ n }) {
  const { model, act } = useReader();
  const verdict = useVerdict();
  if (verdict.at !== n || n === model.brokeAt) return null;
  return (
    <li>
      <Press
        className="tl qt bare red said"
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
  );
}
BrokeByLine.propTypes = { n: PropTypes.number.isRequired };
