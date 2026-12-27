import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { IconButton, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { Press } from "./reader/ReaderParts";
import { count } from "./screenWords";

// Over the words: Conversation or Evals, how they are shown, the search. One
// row of 40 px.

// The search applies this long after the last key, so that a long session is
// not searched again for every letter. The test mirrors this value.
const SEARCH_DEBOUNCE_MS = 150;

const IconTool = React.forwardRef(function IconTool(
  { icon, name, tip = name, small = false, ...props },
  ref,
) {
  return (
    <Tooltip title={tip} arrow>
      {/* A disabled button gives its tooltip no event. */}
      <span>
        <IconButton
          ref={ref}
          className={small ? "small" : undefined}
          aria-label={name}
          {...props}
        >
          <Iconify icon={icon} width={small ? 14 : 16} />
        </IconButton>
      </span>
    </Tooltip>
  );
});
IconTool.propTypes = {
  icon: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  tip: PropTypes.string,
  small: PropTypes.bool,
};

/**
 * `found` as useFind gives it, `current` the match one is on. `onStep(1)` and
 * `onStep(-1)` go to the next and the one before; `onQuery` gets what was
 * typed once somebody has stopped typing, or a step is taken.
 */
function SearchBox({ query, found, current, onQuery, onStep, onClose }) {
  const [text, setText] = useState(query);
  const timer = useRef(null);
  const input = useRef(null);
  useEffect(() => {
    input.current?.focus({ preventScroll: true });
    input.current?.select();
    return () => clearTimeout(timer.current);
  }, []);
  const apply = (value) => {
    clearTimeout(timer.current);
    timer.current = null;
    onQuery(value);
  };
  const change = (value) => {
    setText(value);
    clearTimeout(timer.current);
    if (!value.trim()) {
      apply(value);
      return;
    }
    timer.current = setTimeout(() => apply(value), SEARCH_DEBOUNCE_MS);
  };
  // What still waits applies first, so a step never goes through the matches
  // of the word before.
  const step = (way) => {
    const waits = timer.current !== null;
    if (waits) {
      clearTimeout(timer.current);
      timer.current = null;
    }
    onStep(way, waits ? text : query);
  };
  let words = "";
  if (found.id !== null) words = `Turn ${found.id + 1}`;
  else if (query.trim()) {
    if (!found.total) words = "No matches";
    else if (current === null) words = count(found.total, "match", "matches");
    else words = `${current + 1} of ${found.total}`;
  }
  const none = found.id === null && found.total === 0 && text === query;
  return (
    <div className="search" role="search">
      <Iconify icon="solar:magnifer-linear" width={14} />
      <input
        ref={input}
        type="text"
        value={text}
        placeholder="Search messages or paste a trace ID"
        aria-label="Search messages"
        data-testid="session-search-input"
        spellCheck={false}
        onChange={(event) => change(event.target.value)}
        onKeyDown={(event) => {
          if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
          event.preventDefault();
          step(event.shiftKey ? -1 : 1);
        }}
      />
      {/* Always there, so that a screen reader says the first count too. */}
      <span
        className="cnt"
        data-testid="session-search-count"
        aria-live="polite"
      >
        {words}
      </span>
      <IconTool
        small
        icon="solar:alt-arrow-up-linear"
        name="Previous match"
        tip="Previous match (Shift Enter)"
        data-testid="session-search-prev"
        disabled={none}
        onClick={() => step(-1)}
      />
      <IconTool
        small
        icon="solar:alt-arrow-down-linear"
        name="Next match"
        tip="Next match (Enter)"
        data-testid="session-search-next"
        disabled={none}
        onClick={() => step(1)}
      />
      <IconTool
        small
        icon="solar:close-linear"
        name="Close the search"
        tip="Close the search (Esc)"
        onClick={onClose}
      />
    </div>
  );
}
SearchBox.propTypes = {
  query: PropTypes.string.isRequired,
  found: PropTypes.object.isRequired,
  current: PropTypes.number,
  onQuery: PropTypes.func.isRequired,
  onStep: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

const TABS = [
  { id: "words", name: "Conversation" },
  { id: "evals", name: "Evals" },
];

export default function SessionHead({
  tab,
  onTab,
  evalCount = null,
  onEvalsNear,
  hasEvals = true,
  hasWords,
  raw,
  onRaw,
  allOpen = null,
  onAll,
  find = null,
  onFind,
}) {
  const list = useRef(null);
  const words = tab === "words" && hasWords;
  return (
    <div className={`over${words && find ? " finding" : ""}`}>
      <div
        ref={list}
        className="tabs2"
        role="tablist"
        aria-label="session drawer tabs"
        onKeyDown={(event) => {
          if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
          event.preventDefault();
          event.stopPropagation();
          const other = tab === "words" ? "evals" : "words";
          if (other === "evals" && !hasEvals) return;
          onTab(other);
          list.current
            ?.querySelector(`[data-tab="${other}"]`)
            ?.focus({ preventScroll: true });
        }}
      >
        {TABS.filter(({ id }) => id === "words" || hasEvals).map(
          ({ id, name }) => (
            <Press
              key={id}
              role="tab"
              id={`session-tab-${id}`}
              data-tab={id}
              aria-selected={tab === id}
              aria-controls={`session-panel-${id}`}
              tabIndex={tab === id ? 0 : -1}
              onPointerEnter={id === "evals" ? onEvalsNear : undefined}
              onFocus={id === "evals" ? onEvalsNear : undefined}
              onClick={() => onTab(id)}
            >
              {name}
              {id === "evals" && evalCount > 0 && (
                <span className="nn" data-testid="session-evals-count">
                  {evalCount}
                </span>
              )}
            </Press>
          ),
        )}
      </div>
      {words && find && <SearchBox {...find} />}
      {words && !find && (
        <>
          {allOpen !== null && (
            <Press className="text all" onClick={onAll}>
              {allOpen ? "Fold replies" : "Show replies"}
            </Press>
          )}
          {/* It is switched in the menu; while it is on it says so here. */}
          {raw && (
            <Tooltip title="Show Markdown again" arrow>
              <Press
                className="rawOn"
                aria-label="Raw text is on: show Markdown again"
                onClick={onRaw}
              >
                Raw
                <Iconify icon="solar:close-linear" width={10} />
              </Press>
            </Tooltip>
          )}
          <IconTool
            icon="solar:magnifer-linear"
            name="Search messages"
            tip="Search messages (/)"
            data-find=""
            onClick={onFind}
          />
        </>
      )}
    </div>
  );
}
SessionHead.propTypes = {
  tab: PropTypes.oneOf(["words", "evals"]).isRequired,
  onTab: PropTypes.func.isRequired,
  evalCount: PropTypes.number,
  // The Evals tab has the pointer or the focus: its results can be read.
  onEvalsNear: PropTypes.func,
  // A run or a call has no evals of a whole session.
  hasEvals: PropTypes.bool,
  hasWords: PropTypes.bool,
  raw: PropTypes.bool,
  onRaw: PropTypes.func,
  // Whether every reply is open; null where there is nothing to fold.
  allOpen: PropTypes.bool,
  onAll: PropTypes.func,
  // The search while it is open, see SearchBox.
  find: PropTypes.object,
  onFind: PropTypes.func,
};
