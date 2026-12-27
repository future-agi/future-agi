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
/** The grey lines that hold the reading's place. */
export function HeldPlace({ bar = false }) {
  if (bar) {
    return (
      <div className="barwait" aria-hidden="true">
        <Box component="i" className="sk" sx={{ width: "56%", height: 12 }} />
      </div>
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
// Whether a hand or the keyboard is in the column: what stands in it does not
// step down under them.
const isBusy = (column) =>
  Boolean(column) &&
  (column.matches(":hover") ||
    (column.contains(document.activeElement) &&
      document.activeElement.matches(":focus-visible")));

/**
 * The reading that may be shown now: one that comes after the words waits
 * until the mouse and the keyboard have left the column it steps into. One
 * that was there from the start, or that follows another one, waits for
 * nothing.
 */
export function useWelcome({ id, reading, column, late }) {
  const [shown, setShown] = useState(() => ({ id, reading: null }));
  const there = shown.id === id && shown.reading !== null;
  const waits = Boolean(reading) && late && !there;
  useEffect(() => {
    if (!waits) return undefined;
    const look = () => {
      if (isBusy(column.current)) return false;
      setShown({ id, reading });
      return true;
    };
    if (look()) return undefined;
    const timer = setInterval(() => look() && clearInterval(timer), LOOK_MS);
    return () => clearInterval(timer);
  }, [waits, id, reading, column]);
  if (waits) return null;
  if (reading && shown.reading !== reading) setShown({ id, reading });
  return reading;
}

/**
 * What came over the words while they were in sight: `{over, soft, meet, lay}`.
 * `lay(over)` takes what the reading gives. The first one that comes after the
 * words were drawn moves none of them: `soft` holds the turns that were in
 * sight then (`inSight()`), whose words are only tinted, until somebody goes to
 * one of them (`meet(index)`). `keep(change)` makes the change without moving
 * the turn one reads.
 */
export function useLaid({ id, drawn, inSight, keep }) {
  const [laid, setLaid] = useState({ id, over: null, soft: null });
  const latest = useRef(null);
  latest.current = { id, drawn, inSight, keep, laid };
  const lay = useCallback((over) => {
    const now = latest.current;
    const first = now.laid.id !== now.id || now.laid.over === null;
    const next = (soft) => setLaid({ id: now.id, over, soft });
    if (!over || !first || !now.drawn) {
      next(first ? null : now.laid.soft);
      return;
    }
    // After what is being drawn now, and before it is painted.
    queueMicrotask(() => {
      if (latest.current.id !== now.id) return;
      const soft = new Set(now.inSight());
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
      {bar && <div className="barroom" />}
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
