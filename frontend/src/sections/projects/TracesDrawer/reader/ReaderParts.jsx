import React, {
  useCallback,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import useGoesOn from "src/sections/common/SafeMarkdown/useGoesOn";
import { hideUntilFound, useReader } from "./readerContext";
import { hitProps, lettered, markClass, stretches } from "./readerMarks";
import { tidy } from "./readerText";

// The small parts every piece of the conversation is made of.

/** A bare button: the sheet gives it its look. */
export const Press = React.forwardRef(function Press(
  { className = "", children, ...props },
  ref,
) {
  return (
    <button
      ref={ref}
      type="button"
      className={`press ${className}`.trim()}
      {...props}
    >
      {children}
    </button>
  );
});
Press.propTypes = { className: PropTypes.string, children: PropTypes.node };

/** A small button with only an icon; its tooltip is its name. */
export const IconPress = React.forwardRef(function IconPress(
  { icon, name, tip = name, size = 14, ...props },
  ref,
) {
  return (
    <Tooltip title={tip} arrow>
      <Press ref={ref} className="ib" aria-label={name} {...props}>
        <Iconify icon={icon} width={size} />
      </Press>
    </Tooltip>
  );
});
IconPress.propTypes = {
  icon: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  tip: PropTypes.string,
  size: PropTypes.number,
};

/** A letter in its square: filled and red only for what broke. */
export const Square = ({ n, red = false }) => (
  <i className={`sq${red ? " red" : ""}`} aria-hidden="true">
    {n}
  </i>
);
Square.propTypes = { n: PropTypes.string, red: PropTypes.bool };

/** The letter behind the words of a quote: it leads back to where the letter
 * is explained. */
export function Letter({ n, red }) {
  const { act } = useReader();
  return (
    <Press
      className="fn"
      data-v={n}
      data-to="claim"
      aria-label={`Quote ${n}: back to where it is explained`}
      onClick={(event) =>
        // Pressed with the mouse it gives the focus back to the words.
        act.toClaim(n, event.currentTarget, { mouse: event.detail > 0 })
      }
    >
      <Square n={n} red={red} />
    </Press>
  );
}
Letter.propTypes = { n: PropTypes.string.isRequired, red: PropTypes.bool };

const ARROW = "solar:alt-arrow-right-linear";

/** Everything folded looks the same: an arrow that points at what is inside,
 * then its name. Copied with the words around it, it leaves not its name but
 * a sign that something is missing there. */
export const Fold = React.forwardRef(function Fold(
  { open = false, className = "more", children, ...props },
  ref,
) {
  return (
    <Press ref={ref} className={className} aria-expanded={open} {...props}>
      <Iconify icon={ARROW} width={12} className="iconify arrow" />
      {children}
      {!open && (
        <span className="skips" aria-hidden="true">
          {"[…]\n"}
        </span>
      )}
    </Press>
  );
});
Fold.propTypes = {
  open: PropTypes.bool,
  className: PropTypes.string,
  children: PropTypes.node,
};

/** A turn's number as a way there, with the full stop (`end`) that must not
 * stand alone on the next line. */
export function ToTurn({ n, at = "reply", end = "" }) {
  const { act } = useReader();
  return (
    <span className="glue">
      <Press className="ref" onClick={() => act.go(n - 1, at)}>
        {`turn ${n}`}
      </Press>
      {end}
    </span>
  );
}
ToTurn.propTypes = {
  n: PropTypes.number.isRequired,
  at: PropTypes.oneOf(["reply", "ask"]),
  end: PropTypes.string,
};

/** What stands between backquotes, set as code. */
export const Ticks = ({ text }) =>
  text.split(/`([^`]+)`/).map((part, k) =>
    k % 2 ? (
      <code className="tk" key={k}>
        {part}
      </code>
    ) : (
      part
    ),
  );
Ticks.propTypes = { text: PropTypes.string.isRequired };

// Empty lines are elements of their own, for a message that is cut leaves them
// out.
const EMPTY = /(\n(?:[^\S\n]*\n)+)/;
const airy = (words) =>
  EMPTY.test(words)
    ? words.split(EMPTY).map((part, k) =>
        k % 2 ? (
          <React.Fragment key={String(k)}>
            {"\n"}
            <span className="blank">{part.slice(1)}</span>
          </React.Fragment>
        ) : (
          part
        ),
      )
    : words;

const GLUED = 24;

// One marked stretch, with the letters of the quotes that end there. A
// letter never stands alone at the start of a line: it stays with the last
// word of its quote.
function Marked({ words, mark, last, letters }) {
  const props = {
    className: markClass(mark).join(" "),
    "data-v": mark.n ?? undefined,
  };
  const ends = letters ? lettered(last) : [];
  if (!ends.length) return <mark {...props}>{airy(words)}</mark>;
  const shown = ends.map((one) => (
    <Letter key={one.n} n={one.n} red={one.red} />
  ));
  const k = words.search(/\S+\s*$/);
  if (k <= 0 || words.length - k > GLUED) {
    return (
      <>
        <mark {...props}>{airy(words)}</mark>
        {shown}
      </>
    );
  }
  return (
    <>
      <mark {...props}>{airy(words.slice(0, k))}</mark>
      <span className="glue">
        <mark {...props}>{words.slice(k)}</mark>
        {shown}
      </span>
    </>
  );
}
Marked.propTypes = {
  words: PropTypes.string.isRequired,
  mark: PropTypes.object.isRequired,
  last: PropTypes.array.isRequired,
  letters: PropTypes.bool,
};

// An arrow under a line points at a place in it.
const ARROWS = /^.*\n[^\S\n]*[\^~]+[^\S\n]*$/gm;
/** Whether code may wrap without an arrow in it pointing elsewhere: no line
 * with one under it is longer than there are letters on a line. */
export const mayWrap = (code, letters) =>
  [...code.matchAll(ARROWS)].every(([lines]) => lines.indexOf("\n") <= letters);
// So many letters of code stand on a line of a user's message, at the least.
const ON_A_LINE = { wide: 60, narrow: 40 };

/** Code a user pasted. It wraps, but where that would turn an arrow away from
 * its place it scrolls in itself. */
function Pasted({ code, children }) {
  const { wide } = useReader();
  const [ref, look] = useGoesOn();
  const wraps = mayWrap(code, wide ? ON_A_LINE.wide : ON_A_LINE.narrow);
  return (
    <div
      ref={ref}
      className={`mono${wraps ? " wraps" : ""}`}
      dir="ltr"
      onScroll={look}
      role="group"
      aria-label="Code"
      // Its own scroll is reached with the keyboard.
      tabIndex={0}
    >
      {children}
    </div>
  );
}
Pasted.propTypes = {
  code: PropTypes.string.isRequired,
  children: PropTypes.node,
};

/** Words that are folded away in the page, where the browser's own search
 * still finds them. */
function Tucked({ children, onFound }) {
  const ref = useRef(null);
  const found = useRef(onFound);
  found.current = onFound;
  useLayoutEffect(() => {
    const el = ref.current;
    hideUntilFound(el);
    const show = () => found.current?.();
    el.addEventListener("beforematch", show);
    return () => el.removeEventListener("beforematch", show);
  }, []);
  // Hidden from the start: what is measured before the effect above runs
  // would lay out all of these words.
  return (
    <span ref={ref} hidden className="tucked">
      {children}
    </span>
  );
}
Tucked.propTypes = { children: PropTypes.node, onFound: PropTypes.func };

// The text in pieces, each of one kind: under a mark or not, code or prose, a
// match, folded away in the middle of a long message.
function piecesOf(text, { marks, code, hits, cuts }) {
  const marked = stretches(text, marks);
  const edges = new Set([0, text.length]);
  const add = (from, to) => edges.add(from).add(to);
  marked.forEach((one) => add(one.from, one.to));
  if (code) add(...code);
  hits.forEach((one) => add(one.start, Math.min(one.end, text.length)));
  cuts.forEach((one) => add(one.from, one.to));
  const sorted = [...edges].sort((p, q) => p - q);
  return sorted.slice(0, -1).map((from, k) => {
    const to = sorted[k + 1];
    const over = marked.find((one) => one.from <= from && one.to >= to);
    return {
      words: text.slice(from, to),
      mark: over?.mark ?? null,
      last: over && over.to === to ? over.last : [],
      mono: Boolean(code) && from >= code[0] && to <= code[1],
      hit: hits.find((one) => one.start <= from && one.end >= to) ?? null,
      cut: cuts.findIndex((one) => one.from <= from && one.to >= to),
    };
  });
}

// Neighbours for which `keyOf` gives the same: `[[key, [piece]]]`.
function runsOf(pieces, keyOf) {
  const runs = [];
  pieces.forEach((piece) => {
    const key = keyOf(piece);
    if (runs.length && runs.at(-1)[0] === key) runs.at(-1)[1].push(piece);
    else runs.push([key, [piece]]);
  });
  return runs;
}

const NONE = [];
/**
 * Text as it was typed, with the quotes in it marked. `marks` as TurnOver
 * holds them; `letters={false}` leaves their letters out. `code` sets the
 * stretch `[from, to]` of it as code. `hits` are the matches of a search in
 * it, `current` the one one is on. `cuts` (`{from, to, label}`) are folded
 * away behind a button that names them, which `onCut` opens.
 */
export function MarkedText({
  text,
  marks = NONE,
  letters = true,
  code = null,
  hits = NONE,
  current = null,
  cuts = NONE,
  onCut,
}) {
  const pieces = useMemo(
    () => piecesOf(text, { marks, code, hits, cuts }),
    [text, marks, code, hits, cuts],
  );
  const draw = (piece, k) => {
    const { words, mark, last, hit, mono } = piece;
    let drawn = mono ? words : airy(words);
    if (mark) {
      drawn = (
        <Marked words={words} mark={mark} last={last} letters={letters} />
      );
    }
    if (hit) {
      drawn = (
        <mark className="hit" {...hitProps(hit.index, current)}>
          {drawn}
        </mark>
      );
    }
    return <React.Fragment key={k}>{drawn}</React.Fragment>;
  };
  const inCode = (list) =>
    runsOf(list, (piece) => piece.mono).map(([mono, run], k) => {
      const drawn = run.map(draw);
      return mono ? (
        <Pasted key={k} code={text.slice(...code)}>
          {drawn}
        </Pasted>
      ) : (
        <React.Fragment key={k}>{drawn}</React.Fragment>
      );
    });
  return (
    <>
      {runsOf(pieces, (piece) => piece.cut).map(([cut, run], k) =>
        cut < 0 ? (
          <React.Fragment key={`words-${String(k)}`}>
            {inCode(run)}
          </React.Fragment>
        ) : (
          <React.Fragment key={`cut-${String(k)}`}>
            <Fold className="more mid" onClick={() => onCut?.()}>
              {cuts[cut].label}
            </Fold>
            <Tucked onFound={onCut}>{inCode(run)}</Tucked>
          </React.Fragment>
        ),
      )}
    </>
  );
}
MarkedText.propTypes = {
  text: PropTypes.string.isRequired,
  marks: PropTypes.array,
  letters: PropTypes.bool,
  code: PropTypes.array,
  hits: PropTypes.array,
  current: PropTypes.number,
  cuts: PropTypes.array,
  onCut: PropTypes.func,
};

/** Plain text that is folded away but that the browser's search finds. */
export function Findable({ text, onFound }) {
  const ref = useRef(null);
  const found = useRef(onFound);
  found.current = onFound;
  useLayoutEffect(() => {
    const el = ref.current;
    hideUntilFound(el);
    const show = () => found.current?.();
    el.addEventListener("beforematch", show);
    return () => el.removeEventListener("beforematch", show);
  }, []);
  return (
    <div ref={ref} hidden>
      {text}
    </div>
  );
}
Findable.propTypes = { text: PropTypes.string, onFound: PropTypes.func };

const BESIDE = {
  popperOptions: {
    modifiers: [{ name: "flip", options: { fallbackPlacements: ["top"] } }],
  },
};

/** A line that is cut shows all its words in its tooltip; one that fits has
 * none. The cut element carries the class `t`. */
export function CutTip({ children, ...props }) {
  const [title, setTitle] = useState("");
  const look = useCallback((event) => {
    const el = event.currentTarget.querySelector(".t");
    const cut =
      el &&
      (el.scrollWidth > el.clientWidth ||
        el.scrollHeight > el.clientHeight + 1);
    setTitle(cut ? el.textContent : "");
  }, []);
  return (
    <Tooltip
      title={title}
      arrow
      enterDelay={600}
      enterNextDelay={600}
      // Beside the drawer, where nothing is read; where there is no room
      // above the line, never on the words that stand under it.
      placement="left"
      PopperProps={BESIDE}
    >
      {React.cloneElement(children, {
        ...props,
        onMouseEnter: look,
        onFocus: look,
      })}
    </Tooltip>
  );
}
CutTip.propTypes = { children: PropTypes.element.isRequired };

/** The words of a quote on one line, for its tooltip or its name. */
export const inShort = (text) => `“${tidy(text)}”`;
