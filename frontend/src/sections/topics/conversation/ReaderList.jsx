import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import {
  Press,
  Ticks,
} from "src/sections/projects/TracesDrawer/reader/ReaderParts";
import {
  count,
  grouped,
  plain,
  same,
  tidy,
} from "src/sections/projects/TracesDrawer/reader/readerText";
import {
  isRead,
  nameOf,
  outcomeWords,
  quoteOf,
  sentenceOf,
  usualOutcome,
} from "src/sections/projects/TracesDrawer/reading/readingWords";
import {
  rowWords,
  tally,
} from "src/sections/projects/TracesDrawer/reading/verdictWords";
import { listSx, rowSx } from "./listStyles";
import { ALL, BADLY, ENDS, WALK_PAGE } from "./useConversationWalk";

// The conversations of the topic, opened from "6 of 58". Beside two columns
// the list takes the place of the left one, so the words that broke stay in
// sight, and the arrow keys show each conversation beside it: that is how one
// compares them. One can go through a part of it, those that ended one way.

/** One conversation in a list: its name, how it ended, what the user asked
 * and the words that broke, plain. The row in sight is open: its whole
 * sentence, and its broken words on two lines, in red, which says "here" and
 * nowhere else. */
export const ConversationRow = React.forwardRef(function ConversationRow(
  {
    row,
    id,
    labels,
    current = false,
    opened = false,
    usual,
    day,
    one,
    ...props
  },
  ref,
) {
  const diagnosis = row?.diagnosis;
  const quote = quoteOf(diagnosis);
  const outcome =
    row && isRead(diagnosis) ? outcomeWords(row.outcome, labels) : "";
  const name = row ? nameOf(diagnosis, { ask: row.ask, id, one }) : "…";
  const ask = plain(row?.ask).slice(0, 160);
  let said = "";
  if (quote) said = tidy(quote.text);
  // Said only of one the server says was not read by a model.
  else if (diagnosis?.by_model === false) said = "Not read yet";
  return (
    <Press
      ref={ref}
      className={`row${opened ? " was" : ""}`}
      aria-current={current ? "true" : undefined}
      {...props}
    >
      <span className="t">
        <Ticks text={name} />
      </span>
      <span className={`o${row?.outcome === usual ? " usual" : ""}`}>
        {[rowWords(diagnosis?.verdict, diagnosis?.broke_turn), outcome, day]
          .filter(Boolean)
          .join(", ")}
      </span>
      {ask && !same(ask, name) && (
        <span className="a">
          <span className="sr">Asked: </span>
          {ask}
        </span>
      )}
      {diagnosis?.failure_present && (
        <span className="y" dir="auto">
          <Ticks text={sentenceOf(diagnosis, one)} />
        </span>
      )}
      {said && (
        <span className="s">
          {current && quote ? (
            <span className={`q${quote.broke ? " red" : ""}`}>{said}</span>
          ) : (
            said
          )}
        </span>
      )}
      <span className="sr">
        {opened ? ", opened before" : ", not opened yet"}
      </span>
    </Press>
  );
});
ConversationRow.propTypes = {
  // A row of the topic's list; null until it was read.
  row: PropTypes.object,
  id: PropTypes.string,
  labels: PropTypes.object,
  current: PropTypes.bool,
  opened: PropTypes.bool,
  // The outcome most rows have: another one stands out.
  usual: PropTypes.string,
  day: PropTypes.string,
  one: PropTypes.string,
};

// The parts one can choose, each with how many it holds. Those that ended
// badly are one of them only where that is more than one outcome, or chosen.
function Parts({ only, onOnly, counts, labels }) {
  const { every, outcomes, badly } = counts;
  if (!outcomes) return null;
  const has = ENDS.filter((outcome) => outcomes[outcome] > 0);
  if (has.length < 2 && only === ALL) return null;
  const twice = badly === outcomes.unresolved || badly === outcomes.escalated;
  const parts = [
    [ALL, "All", every],
    ...(only === BADLY || (badly > 0 && !twice)
      ? [[BADLY, "Ended badly", badly]]
      : []),
    ...has.map((outcome) => [
      outcome,
      outcomeWords(outcome, labels),
      outcomes[outcome],
    ]),
  ];
  return (
    <div
      className="parts"
      role="group"
      aria-label="Only those that ended this way"
    >
      {parts.map(([part, name, n]) => (
        <Press
          key={part || "all"}
          className="part"
          aria-pressed={only === part}
          onClick={(event) => {
            // Pressed with the mouse it gives the focus to the row.
            if (event.detail > 0) event.currentTarget.blur();
            onOnly(part);
          }}
        >
          {name} <span>{Number.isFinite(n) ? grouped(n) : ""}</span>
        </Press>
      ))}
    </div>
  );
}
Parts.propTypes = {
  only: PropTypes.string.isRequired,
  onOnly: PropTypes.func.isRequired,
  counts: PropTypes.object.isRequired,
  labels: PropTypes.object,
};

/**
 * The list (WalkListProps in screenTypes). `walk` is what useConversationWalk
 * returns, `only` the part it goes through and `onOnly(part)` changes that,
 * `opened` the ids opened in this browser.
 */
export default function ReaderList({
  walk,
  only,
  onOnly,
  name = "",
  labels,
  one,
  opened,
  wide,
  onPick,
  onShow,
  onClose,
  register,
}) {
  const { ids, total, index, rowAt, show, counts } = walk;
  const here = Math.max(
    0,
    index < 0 ? Math.min(walk.stand ?? 0, ids.length - 1) : index,
  );
  const first = Math.floor(here / WALK_PAGE);
  const [pages, setPages] = useState([first, first]);
  // The line the keyboard is on: the open conversation beside two columns.
  const [line, setLine] = useState(here);
  const ref = useRef(null);
  // Escape gives back the part it was opened with.
  const was = useRef(only);
  const [from, to] = pages;
  const start = from * WALK_PAGE;
  const end = Math.min(ids.length, (to + 1) * WALK_PAGE);

  useEffect(() => {
    show(Array.from({ length: to - from + 1 }, (_, k) => from + k));
  }, [show, from, to]);
  useEffect(() => () => show([]), [show]);

  // The row one came from stands a third of the way down, with some before and
  // some after it, also once the rows have their words and with them their
  // height. As soon as somebody moves, the list only follows.
  const moved = useRef(false);
  const move = (to1) => {
    if (to1 < 0 || to1 >= ids.length) return;
    moved.current = true;
    const page = Math.floor(to1 / WALK_PAGE);
    // The next page is added to those shown; one far away stands alone.
    setPages(([a, b]) =>
      page < a - 1 || page > b + 1
        ? [page, page]
        : [Math.min(a, page), Math.max(b, page)],
    );
    setLine(to1);
    if (wide) onShow(ids[to1]);
  };
  const mover = useRef(move);
  mover.current = move;
  const lineRef = useRef(line);
  lineRef.current = line;
  useEffect(() => {
    register((d) => mover.current(lineRef.current + d));
    return () => register(null);
  }, [register]);
  const put = useCallback(() => {
    const box = ref.current;
    const row = box?.querySelector(`[data-line="${line}"]`);
    if (!row) return;
    if (moved.current) row.scrollIntoView?.({ block: "nearest" });
    else box.scrollTop = row.offsetTop - box.clientHeight / 3;
  }, [line]);
  const focusLine = useCallback(() => {
    ref.current
      ?.querySelector(`[data-line="${line}"]`)
      ?.focus({ preventScroll: true });
    put();
  }, [line, put]);
  const [chosen, setChosen] = useState(only);
  useLayoutEffect(() => {
    // Pressed with a key, the choice keeps the focus.
    if (document.activeElement?.closest(".parts")) put();
    else focusLine();
  }, [focusLine, put, from, to, chosen]);
  const known = ids.slice(start, end).filter((_, k) => rowAt(start + k)).length;
  useLayoutEffect(() => {
    if (!moved.current) put();
  }, [put, known]);
  // The row in sight opens, and may have grown over the edge.
  useLayoutEffect(put, [put, index]);
  const letGo = () => {
    moved.current = true;
  };
  // Another part: the list begins anew around the same place, and where the
  // open one is not in it the next that is stands beside it.
  const listed = ids.length > 0;
  useLayoutEffect(() => {
    if (chosen === only || !listed) return;
    setChosen(only);
    moved.current = false;
    setPages([first, first]);
    setLine(here);
    if (index < 0 && wide && ids[here]) onShow(ids[here]);
  }, [chosen, only, listed, first, here, index, wide, ids, onShow]);
  // More rows: the keyboard goes on at the first of them.
  const more = (pages1, to1) => {
    letGo();
    setPages(pages1);
    setLine(to1);
  };

  const every = counts.every ?? total;
  const seen = ids.filter((id) => opened.has(id)).length;
  const checks = tally(walk.checked, every);
  const next =
    ids.find((id, k) => k > here && !opened.has(id)) ??
    ids.find((id) => !opened.has(id));
  const shown = ids.slice(start, end);
  const usual = usualOutcome(shown.map((_, k) => rowAt(start + k)));
  const onKeyDown = (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      if (was.current !== only) onOnly(was.current);
      onClose({ back: true, undo: true });
      return;
    }
    if (event.key === "Tab") {
      // From the row to the buttons before and after the rows; leaving at
      // either end closes the list.
      const stops = [...ref.current.querySelectorAll("button")].filter(
        (button) => button.tabIndex >= 0 && !button.disabled,
      );
      const last = event.shiftKey ? stops[0] : stops.at(-1);
      if (document.activeElement !== last) return;
      event.preventDefault();
      onClose({ back: true });
      return;
    }
    // From one of those buttons the arrows lead back to the row.
    if (!event.target.closest("[data-line]") && /^Arrow/.test(event.key)) {
      event.preventDefault();
      event.stopPropagation();
      focusLine();
      return;
    }
    const goal = {
      ArrowDown: line + 1,
      ArrowUp: line - 1,
      Home: 0,
      End: ids.length - 1,
    }[event.key];
    if (goal === undefined) return;
    event.preventDefault();
    event.stopPropagation();
    move(goal);
  };
  return (
    // The arrows move between its rows, one Tab stop for all of them; the
    // buttons before and after them are stops of their own.
    <Box
      className="list"
      ref={ref}
      role="group"
      aria-label="Conversations of this topic, use the arrow keys, Tab for the buttons around them"
      data-wide={wide ? "" : undefined}
      sx={[listSx, rowSx]}
      onKeyDown={onKeyDown}
      onWheel={letGo}
      onTouchMove={letGo}
      onPointerDown={letGo}
    >
      <div className="top">
        <div className="lh">
          <h3 dir="auto">{name}</h3>
          {next && (
            <Press className="text" onClick={() => onPick(next)}>
              Next not opened
            </Press>
          )}
        </div>
        <p className="tally">
          {checks ||
            `${grouped(seen)} of ${grouped(total)} opened, none checked yet`}
        </p>
        <Parts only={only} onOnly={onOnly} counts={counts} labels={labels} />
      </div>
      {start > 0 && (
        <div className="edge">
          <Press
            className="text"
            onClick={() => more([from - 1, to], start - 1)}
          >
            {`Show ${WALK_PAGE} newer`}
          </Press>
        </div>
      )}
      <ol>
        {shown.map((id, k) => (
          <li key={id}>
            <ConversationRow
              row={rowAt(start + k)}
              id={id}
              one={one}
              labels={labels}
              usual={usual}
              opened={opened.has(id)}
              current={start + k === index}
              data-line={start + k}
              tabIndex={start + k === line ? 0 : -1}
              onClick={() => onPick(id)}
            />
          </li>
        ))}
      </ol>
      {end < ids.length && (
        <div className="edge">
          <Press className="text" onClick={() => more([from, to + 1], end)}>
            {`Show ${count(Math.min(WALK_PAGE, ids.length - end), "more", "more")}`}
          </Press>
        </div>
      )}
    </Box>
  );
}
ReaderList.propTypes = {
  walk: PropTypes.object.isRequired,
  only: PropTypes.string.isRequired,
  onOnly: PropTypes.func.isRequired,
  // The topic's.
  name: PropTypes.string,
  labels: PropTypes.object,
  one: PropTypes.string,
  opened: PropTypes.instanceOf(Set).isRequired,
  wide: PropTypes.bool,
  onPick: PropTypes.func.isRequired,
  onShow: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  register: PropTypes.func.isRequired,
};

/** What the opener gives its list: all of ReaderList's but what the screen
 * that shows it adds. */
export const ListContext = createContext(null);

/** The list as a walk hands it over (`walk.List`): one component for as long as
 * the topic page is there. */
export function TopicList(props) {
  const given = useContext(ListContext);
  return given ? <ReaderList {...given} {...props} /> : null;
}
