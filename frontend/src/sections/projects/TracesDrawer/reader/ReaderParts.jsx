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
import { ASKED } from "../reading/readerCounts";
import { useVerdict } from "../reading/verdictContext";
import { aboutQuote, noOf } from "./conversationModel";
import { hideUntilFound, useReader } from "./readerContext";
import { lettered, markClass, stretches } from "./readerMarks";
import { tidy } from "./readerText";
import { WHO } from "./words";

// The small parts every piece of the reader is made of.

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

/** A letter in its square: filled and red only for what broke. */
export const Square = ({ n, red = false }) => (
  <i className={`sq${red ? " red" : ""}`} aria-hidden="true">
    {n}
  </i>
);
Square.propTypes = { n: PropTypes.string, red: PropTypes.bool };

/** The letter of a quote. In the claim it leads to the words (`to="words"`),
 * in the words back to the claim. */
export function Letter({ v, to, red = v.red }) {
  const { model, act } = useReader();
  const verdict = useVerdict();
  const words = tidy(v.q);
  const button = (
    <Press
      className="fn"
      data-v={v.n}
      data-to={to}
      aria-label={
        to === "words"
          ? `Quote ${v.n}, ${aboutQuote(model, v, verdict)}: ${words}`
          : `Quote ${v.n}: back to the reading`
      }
      onClick={(event) => {
        // Pressed with the mouse it gives the focus back to the words.
        const mouse = event.detail > 0;
        if (to === "words") act.toWords(v.n, { mouse });
        else act.toClaim(v.n, event.currentTarget, { mouse });
      }}
    >
      <Square n={v.n} red={red} />
    </Press>
  );
  return to === "words" ? (
    <Tooltip title={`“${words}”`} arrow>
      {button}
    </Tooltip>
  ) : (
    button
  );
}
Letter.propTypes = {
  v: PropTypes.object.isRequired,
  to: PropTypes.oneOf(["words", "claim"]).isRequired,
  red: PropTypes.bool,
};

/** A name or number of the sentence, `words`, as the way to its place in the
 * conversation; hover and focus light both ends, the tooltip says where it
 * is. */
export function Door({ door, words }) {
  const { model, act } = useReader();
  const verdict = useVerdict();
  const { n, v, id, msg } = door;
  let where = `Turn ${noOf(model, n ?? msg.x)}`;
  if (v && v.n !== ASKED) {
    where = `Quote ${v.n}, ${aboutQuote(model, v, verdict)}`;
  } else if (msg) where = `${WHO[msg.role]}, turn ${noOf(model, msg.x)}`;
  return (
    <Tooltip title={where} arrow describeChild>
      <Press
        className="door"
        data-v={n ? undefined : id}
        data-to="words"
        onClick={(event) => {
          if (n) act.go(n, "reply");
          else act.toWords(id, { mouse: event.detail > 0 });
        }}
      >
        {words}
      </Press>
    </Tooltip>
  );
}
Door.propTypes = {
  door: PropTypes.object.isRequired,
  words: PropTypes.string.isRequired,
};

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
  const { model, act } = useReader();
  return (
    <span className="glue">
      <Press className="ref" onClick={() => act.go(n, at)}>
        {`turn ${noOf(model, n)}`}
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

/** The way to the whole conversation in Observe, where there is one. */
export function InObserve() {
  const { act } = useReader();
  return act.openObserve ? (
    <Press className="ref" onClick={act.openObserve}>
      Open in Observe
    </Press>
  ) : null;
}

const GLUED = 24;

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
    <Letter key={one.n} v={one.v} to="claim" red={one.red} />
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

/** Code a user pasted: it does not wrap, for an arrow under a line points at
 * a place in it, and scrolls in itself. */
function Pasted({ children }) {
  const [ref, look] = useGoesOn();
  return (
    <div
      ref={ref}
      className="mono"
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
Pasted.propTypes = { children: PropTypes.node };

/**
 * Text as it was typed, with the quotes in it marked. `marks` as `marksOf`
 * gives them; `letters={false}` leaves the letters out. `code` sets the
 * stretch `[from, to]` of it as code.
 */
export function MarkedText({ text, marks, letters = true, code = null }) {
  const { model } = useReader();
  const pieces = useMemo(() => {
    const found = stretches(text, marks);
    const cuts = new Set([0, text.length, ...(code ?? [])]);
    found.forEach((one) => cuts.add(one.from).add(one.to));
    const sorted = [...cuts].sort((p, q) => p - q);
    return sorted.slice(0, -1).map((from, k) => {
      const to = sorted[k + 1];
      const over = found.find((one) => one.from <= from && one.to >= to);
      return {
        words: text.slice(from, to),
        mark: over?.mark ?? null,
        last: over && over.to === to ? over.last : [],
        mono: Boolean(code) && from >= code[0] && to <= code[1],
      };
    });
  }, [text, marks, code]);
  const drawn = (list) =>
    list.map((piece, k) =>
      piece.mark ? (
        <Marked
          key={k}
          words={piece.words}
          mark={piece.mark}
          last={piece.last.map((one) => ({
            ...one,
            v: model.ev.find((v) => v.n === one.n),
          }))}
          letters={letters}
        />
      ) : (
        <React.Fragment key={k}>
          {piece.mono ? piece.words : airy(piece.words)}
        </React.Fragment>
      ),
    );
  if (!code) return <>{drawn(pieces)}</>;
  const mono = pieces.map((piece) => piece.mono);
  const first = mono.indexOf(true);
  const after = mono.lastIndexOf(true) + 1;
  return (
    <>
      {drawn(pieces.slice(0, first))}
      <Pasted>{drawn(pieces.slice(first, after))}</Pasted>
      {drawn(pieces.slice(after))}
    </>
  );
}
MarkedText.propTypes = {
  text: PropTypes.string.isRequired,
  marks: PropTypes.array.isRequired,
  letters: PropTypes.bool,
  code: PropTypes.array,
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
  // Hidden from the start: what is measured before the effect above runs
  // would lay out all of these words.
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
