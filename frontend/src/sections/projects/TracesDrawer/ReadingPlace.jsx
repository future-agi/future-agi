import React, {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { useReader } from "./reader/readerContext";

// The place of the reading in the left column. What a reading says is a piece
// of its own, loaded with the first one there is: whoever has no reading never
// downloads it. Until it is there its place can be held with grey lines as
// tall as the usual one, where the list the session was opened from knows that
// it was read. Without a reading nothing stands here, no gap and no word.

const load = () => import("./reading/SessionReading");
const SessionReading = lazy(load);
/** Loads what a reading needs ahead of the first one, for a page all of whose
 * conversations have one. */
export const preloadReading = () => {
  load().catch(() => {});
};

// Without the part that draws it there is no reading, and nothing is said.
class Quiet extends React.Component {
  constructor(props) {
    super(props);
    this.state = { failed: false };
  }

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    return this.state.failed ? null : this.props.children;
  }
}
Quiet.propTypes = { children: PropTypes.node };

// The usual reading, line by line: [width, height, room under it].
const LINES = [
  ["64%", 16, 16],
  ["96%", 12, 10],
  ["88%", 12, 10],
  ["52%", 12, 18],
  ["46%", 12, 20],
  ["40%", 10, 22],
  ["92%", 10, 10],
  ["60%", 10, 14],
  ["76%", 10, 14],
  ["54%", 10, 0],
];
// In one column the reading is a line of this height under the bar.
const barRoom = { height: 36, display: "flex", alignItems: "center" };
/** The grey lines that hold the reading's place. */
export function HeldPlace({ bar = false }) {
  if (bar) {
    return (
      <Box className="barwait" aria-hidden="true" sx={barRoom}>
        <Box component="i" className="sk" sx={{ width: "56%", height: 12 }} />
      </Box>
    );
  }
  return (
    <Box
      className="held"
      aria-hidden="true"
      data-testid="reading-held"
      sx={{ pt: "4px" }}
    >
      {LINES.map(([width, height, under], k) => (
        <Box
          key={String(k)}
          component="i"
          className="sk"
          sx={{ width, height, mb: `${under}px` }}
        />
      ))}
    </Box>
  );
}
HeldPlace.propTypes = { bar: PropTypes.bool };

const LOOK_MS = 200;
// So long after its last move a hand is still at work where it was.
const HAND_MS = 2000;
// Whether a hand or the keyboard is at work in the column: what stands in it
// does not step down under them. A mouse that only lies there, as after the
// click on a row this opened over, is no hand at work.
const isBusy = (column, moved) =>
  Boolean(column) &&
  ((column.matches(":hover") && Date.now() - moved < HAND_MS) ||
    (column.contains(document.activeElement) &&
      document.activeElement.matches(":focus-visible")));

/** When a hand last moved, pressed or scrolled in the column, as a ref. */
function useHand(column) {
  const moved = useRef(0);
  useEffect(() => {
    if (!column) return undefined;
    let was = null;
    const note = (event) => {
      // What slides under a mouse at rest is told as a move as well.
      const at = `${event.screenX}:${event.screenY}`;
      const isMove = event.type === "mousemove";
      const isStill = isMove && (was === null || was === at);
      if (isMove) was = at;
      if (isStill || !column.current?.contains(event.target)) return;
      moved.current = Date.now();
    };
    const kinds = ["mousemove", "mousedown", "wheel"];
    const how = { capture: true, passive: true };
    kinds.forEach((kind) => document.addEventListener(kind, note, how));
    return () =>
      kinds.forEach((kind) => document.removeEventListener(kind, note, how));
  }, [column]);
  return moved;
}

/**
 * The reading that may be shown now: one that comes after the words waits
 * until neither a hand nor the keyboard is at work in the column it steps into.
 * One that was there from the start, or that follows another one, waits for
 * nothing. In one column there is nothing to wait for (`column` null): its line
 * comes in over the words, and `keep(change)` holds them still.
 */
export function useWelcome({ id, reading, column, late, keep = null }) {
  const [shown, setShown] = useState(() => ({ id, reading: null }));
  const there = shown.id === id && shown.reading !== null;
  const waits = Boolean(reading) && late && !there;
  const hold = useRef(keep);
  hold.current = keep;
  const hand = useHand(column);
  useEffect(() => {
    if (!waits) return undefined;
    let live = true;
    const show = () => live && setShown({ id, reading });
    const look = () => {
      if (column && isBusy(column.current, hand.current)) return false;
      // After what is being drawn now, and before it is painted.
      if (hold.current) queueMicrotask(() => live && hold.current(show));
      else show();
      return true;
    };
    if (look()) return () => (live = false);
    const timer = setInterval(() => look() && clearInterval(timer), LOOK_MS);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [waits, id, reading, column, hand]);
  if (waits) return null;
  if (reading && shown.reading !== reading) setShown({ id, reading });
  return reading;
}

// What of a turn takes room once it is laid over it: the line above the reply,
// what is marked, and by that what folds and which calls are open.
const shapeOf = (turn) =>
  JSON.stringify([
    turn?.here && [turn.here.message, turn.here.notes.length],
    [...(turn?.marks ?? [])].map(([at, marks]) => [at, marks.length]),
    [...(turn?.callMarks ?? [])].map(([at, marks]) => [at, marks.length]),
    Boolean(turn?.answers),
    turn?.above ?? null,
  ]);

/**
 * What came over the words while they were in sight: `{over, soft, meet, lay}`.
 * `lay(over, partial)` takes what the reading gives, `partial` where it is that
 * of the session's row alone, and more will be known. What becomes known after
 * the words were drawn moves none of them: `soft` holds the turns it is of that
 * were in sight then (`inSight()`), whose words are only tinted, until somebody
 * goes to one of them (`meet(index)`). `keep(change)` makes the change without
 * moving the turn one reads.
 */
export function useLaid({ id, drawn, inSight, keep }) {
  const [laid, setLaid] = useState({ id, over: null, soft: null });
  const latest = useRef(null);
  latest.current = { id, drawn, inSight, keep, laid };
  const lay = useCallback((over, partial = false) => {
    const now = latest.current;
    const was = now.laid.id === now.id ? now.laid : null;
    const comesIn = !was?.over || was.partial;
    const next = (soft) => setLaid({ id: now.id, over, soft, partial });
    if (!over || !comesIn || !now.drawn) {
      next(was?.over ? was.soft : null);
      return;
    }
    // After what is being drawn now, and before it is painted.
    queueMicrotask(() => {
      if (latest.current.id !== now.id) return;
      const changed = now
        .inSight()
        .filter(
          (index) =>
            shapeOf(was?.over?.turns.get(index)) !==
            shapeOf(over.turns.get(index)),
        );
      const soft = new Set([...(was?.soft ?? []), ...changed]);
      now.keep(() => next(soft));
    });
  }, []);
  const meet = useCallback((index) => {
    setLaid((was) => {
      if (!was.soft?.has(index)) return was;
      const soft = new Set(was.soft);
      soft.delete(index);
      return { ...was, soft };
    });
  }, []);
  const mine = laid.id === id;
  return {
    over: mine ? laid.over : null,
    soft: mine ? laid.soft : null,
    meet,
    lay,
  };
}

/**
 * The reading, or what holds its place. `held`: the grey lines stand there
 * while it is `waiting`. All else is SessionReading's. In one column `barred`
 * leaves a line under the bar.
 */
export default function ReadingPlace({
  reading,
  waiting = false,
  held = false,
  ...props
}) {
  const { wide } = useReader();
  const { barred = false } = props;
  const bar = !wide && barred;
  const grey = held && !props.hidden ? <HeldPlace bar={bar} /> : null;
  if (!reading) return waiting ? grey : null;
  return (
    <Quiet>
      {bar && !props.hidden && <Box className="barroom" sx={barRoom} />}
      <Suspense fallback={grey}>
        <SessionReading reading={reading} wide={wide} {...props} />
      </Suspense>
    </Quiet>
  );
}
ReadingPlace.propTypes = {
  reading: PropTypes.object,
  waiting: PropTypes.bool,
  held: PropTypes.bool,
  hidden: PropTypes.bool,
  barred: PropTypes.bool,
};
