import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Menu, MenuItem, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  callsWords,
  chooseTurns,
  gapName,
  lettersOf,
  withQuotes,
} from "./conversationModel";
import { useReader } from "./readerContext";
import { CutTip, Press, Square } from "./ReaderParts";
import { count, find, sizeOf, tidy } from "./readerText";
import { exactMoney, lasted, money, time, WHO } from "./words";

// The turns of the conversation, the way through it: beside two columns one
// line a turn in the user's own words, with the one figure a person chose at
// its end, in one column the same turns as numbers. What is said of a turn
// stands in its line and under it. Every loaded turn is listed; the list
// scrolls by itself.

const TWO_LINES = 44;

// ---- The figure at the end of a line ----

const centsOf = (turns) => {
  const top = Math.max(...turns.map((one) => one.cost ?? 0));
  if (top >= 1) return 2;
  return top >= 0.1 ? 3 : 4;
};
const FIGURES = {
  duration: {
    name: "Duration",
    of: (one) => one.latencyMs,
    say: (value) => lasted(value),
    most: "the slowest here",
  },
  cost: {
    name: "Cost",
    of: (one) => one.cost,
    // As many digits in every line, so that they compare at a glance.
    say: (value, turns) => {
      const digits = centsOf(turns);
      const least = 10 ** -digits;
      return value < least
        ? `<$${least.toFixed(digits)}`
        : `$${value.toFixed(digits)}`;
    },
    most: "the dearest here",
  },
  tokens: {
    name: "Tokens",
    of: (one) => one.tokens,
    say: (value) => value.toLocaleString("en-US"),
    most: "the most tokens here",
  },
};

/** The figures that were recorded of these turns, in the order offered. */
export const figuresOf = (exchanges) =>
  Object.keys(FIGURES).filter((key) =>
    exchanges.some((one) => FIGURES[key].of(one) > 0),
  );

function FigureHead({ figures, figure, onFigure }) {
  const [anchor, setAnchor] = useState(null);
  if (!figure) return null;
  const { name } = FIGURES[figure];
  if (figures.length < 2) return <span className="fh">{name}</span>;
  return (
    <>
      <Tooltip title="What the lines show" arrow describeChild>
        <Press
          className="text fh"
          aria-haspopup="menu"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
        >
          {name}
          <Iconify icon="solar:alt-arrow-down-linear" width={10} />
        </Press>
      </Tooltip>
      <Menu
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
      >
        {figures.map((key) => (
          <MenuItem
            key={key}
            selected={key === figure}
            onClick={() => {
              setAnchor(null);
              onFigure(key);
            }}
          >
            {FIGURES[key].name}
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
FigureHead.propTypes = {
  figures: PropTypes.array.isRequired,
  figure: PropTypes.string,
  onFigure: PropTypes.func.isRequired,
};

// The largest one stands out where it is alone at the top.
function useFigures(exchanges, figure) {
  return useMemo(() => {
    if (!figure) return () => null;
    const { of, say, most } = FIGURES[figure];
    const values = exchanges.map((one) => of(one) || 0);
    const top = Math.max(0, ...values);
    const alone =
      exchanges.length > 2 &&
      values.filter((value) => value === top).length < 2;
    return (one) => {
      const value = of(one);
      const isTop = alone && value > 0 && value === top;
      return {
        text: value > 0 ? say(value, exchanges) : "",
        top: isTop,
        more: isTop ? most : "",
      };
    };
  }, [exchanges, figure]);
}

// ---- One line ----

function Line({
  turn,
  over,
  current,
  first,
  figure,
  found,
  searching,
  onPress,
  choosing,
}) {
  const { exchange, n, at, says } = turn;
  const { toolCount, failedToolCount, failedTools } = exchange;
  const isUser = turn.first === "user";
  const letters = lettersOf(over);
  const said = over?.said;
  // Of a turn that lists only some of its calls the number is not known, but
  // those that failed among them are.
  const failures = failedToolCount ?? failedTools.length;
  const failed = failures > 0;
  const calls = failed ? callsWords(toolCount, failures, failedTools) : "";
  const name = [
    choosing ? `It broke in turn ${n}` : `Turn ${n}`,
    over?.tag?.text,
    calls,
  ].filter(Boolean);
  const facts = [
    `Turn ${n}`,
    at && time(at),
    exchange.latencyMs > 0 && lasted(exchange.latencyMs),
    exchange.tokens > 0 && count(exchange.tokens, "token"),
    exactMoney(exchange.cost) && money(exchange.cost),
    figure?.more,
  ].filter(Boolean);
  return (
    <CutTip>
      <Press
        className={`tl${isUser ? "" : " dim"}${searching && !found ? " miss" : ""}${choosing ? " pick" : ""}`}
        data-go={n}
        tabIndex={current || first ? 0 : -1}
        aria-current={current ? "true" : undefined}
        aria-label={`${name.join(", ")}${withQuotes(letters)}: ${says.slice(0, 160)}`}
        onClick={(event) => onPress(turn.index, event.detail === 0)}
      >
        <span className="n">{n}</span>
        <span className="t">
          {said ? (
            <>
              {said.further && "… "}
              <span className="q">{tidy(said.text)}</span>
            </>
          ) : (
            `${isUser ? "" : `${WHO[turn.first]}: `}${says.slice(0, 220)}`
          )}
        </span>
        {said && (
          <i className="sq" data-v={said.n}>
            {said.n}
          </i>
        )}
        <span className="ends">
          {failed && (
            <Tooltip title={calls} arrow>
              <span className="fl">
                <Iconify icon="solar:toolbox-linear" width={13} />
              </span>
            </Tooltip>
          )}
          {over?.tag && (
            <Tooltip title={over.tag.tip ?? ""} arrow>
              <span className={`bk${over.tag.red ? " red" : ""}`}>
                {over.tag.text}
              </span>
            </Tooltip>
          )}
          {searching && found > 0 && (
            <span className="hc" aria-label={count(found, "match", "matches")}>
              {found}
            </span>
          )}
          {!searching && figure && (
            <Tooltip title={facts.join(" · ")} arrow>
              <span className={`fg${figure.top ? " most" : ""}`}>
                {figure.text}
              </span>
            </Tooltip>
          )}
        </span>
      </Press>
    </CutTip>
  );
}
Line.propTypes = {
  turn: PropTypes.object.isRequired,
  over: PropTypes.object,
  current: PropTypes.bool,
  first: PropTypes.bool,
  figure: PropTypes.object,
  found: PropTypes.number,
  searching: PropTypes.bool,
  onPress: PropTypes.func.isRequired,
  choosing: PropTypes.bool,
};

const NotLoaded = ({ from, to, onLoad }) => (
  <li>
    <Tooltip title="A click loads them" arrow describeChild>
      <Press className="tl skip" tabIndex={-1} onClick={() => onLoad(from - 1)}>
        <span className="n" aria-hidden="true">
          …
        </span>
        <span className="t">
          {from === to
            ? `Turn ${from} is not loaded yet`
            : `Turns ${from} to ${to} are not loaded yet`}
        </span>
      </Press>
    </Tooltip>
  </li>
);
NotLoaded.propTypes = {
  from: PropTypes.number.isRequired,
  to: PropTypes.number.isRequired,
  onLoad: PropTypes.func.isRequired,
};

// The turns that are not there, by the turn they stand before: a gap between
// two stretches, and what comes after the last one.
function gapsOf(loaded, total) {
  const gaps = new Map();
  loaded.forEach(([from], k) => {
    const before = k ? loaded[k - 1][1] + 1 : 0;
    if (from > before) gaps.set(from, [before + 1, from]);
  });
  const end = (loaded.at(-1)?.[1] ?? -1) + 1;
  return { gaps, rest: total > end && end > 0 ? [end + 1, total] : null };
}

// ---- The arrows ----

// They go from line to line and the words follow; Page Up and Page Down go ten
// turns.
function useArrows(reading, onPress) {
  const { model, act } = useReader();
  return useCallback(
    (event) => {
      const button = event.target.closest?.("button");
      const list = event.currentTarget;
      if (!button || event.altKey || event.ctrlKey || event.metaKey) return;
      const way = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[
        event.key
      ];
      const { turns } = model;
      const at = turns.findIndex((turn) => turn.index === reading);
      const far = {
        Home: 0,
        End: turns.length - 1,
        PageUp: Math.max(0, at - 10),
        PageDown: Math.min(turns.length - 1, at + 10),
      }[event.key];
      if (!way && far === undefined) return;
      event.preventDefault();
      event.stopPropagation();
      const take = (index) => onPress(index, true);
      if (far !== undefined) {
        const { index, n } = turns[far];
        take(index);
        list.querySelector(`[data-go="${n}"]`)?.focus();
        return;
      }
      const all = [...list.querySelectorAll("button")];
      const to = all[all.indexOf(button) + way];
      if (!to) return;
      to.focus();
      if (to.dataset.v && to.dataset.to)
        act.toWords(to.dataset.v, { stay: true });
      else if (to.dataset.go) take(Number(to.dataset.go) - 1);
    },
    [model, act, reading, onPress],
  );
}

// ---- The list ----

// The user's quoted words stand in the turn's own line, others under it.
function useUnder(over) {
  return useMemo(() => {
    const under = new Map();
    const of = (index) => {
      if (!under.has(index)) under.set(index, { said: null, rest: [] });
      return under.get(index);
    };
    over?.quotes.forEach((quote) => {
      if (!quote.at) return;
      const { index, role } = quote.at;
      const turn = of(index);
      if (role === "user" && !turn.said) turn.said = quote;
      else turn.rest.push(quote);
    });
    return under;
  }, [over]);
}

// The words of the reply that broke have two lines, also once somebody found
// the reading wrong: no line of the list moves then.
const isLong = (quote, broke) =>
  quote.at.index === broke?.index &&
  quote.at.message === broke.message &&
  sizeOf(tidy(quote.text)) > TWO_LINES;

/** The turns, one line each (TurnListProps in screenTypes). */
export default function TurnList({
  exchanges,
  loaded,
  total,
  reading,
  figure: wish,
  onFigure,
  found,
  over,
  onGo,
  onLoad,
  onChoose = null,
}) {
  const { model, act } = useReader();
  const ref = useRef(null);
  const figures = useMemo(() => figuresOf(exchanges), [exchanges]);
  const figure = figures.includes(wish) ? wish : figures[0] ?? null;
  const figureOf = useFigures(exchanges, figure);
  const under = useUnder(over);
  const { gaps, rest } = useMemo(
    () => gapsOf(loaded, total ?? exchanges.length),
    [loaded, total, exchanges.length],
  );
  const go = useCallback((index, stay) => onGo(index, { stay }), [onGo]);
  // While one chooses only a press is the choice; the arrows still only go.
  const onPress = onChoose ? (index) => onChoose(index) : go;
  const onKeyDown = useArrows(reading, go);
  // The line of the turn one reads stays in sight: only the list scrolls for
  // it, and not under a hand that is about to press one.
  useLayoutEffect(() => {
    const list = ref.current;
    const line = list?.querySelector("[aria-current]");
    if (!line || list.matches(":hover")) return;
    const top = line.offsetTop - list.offsetTop;
    const bottom = top + line.offsetHeight;
    if (top < list.scrollTop + 26) list.scrollTop = Math.max(0, top - 52);
    else if (bottom > list.scrollTop + list.clientHeight - 26) {
      list.scrollTop = bottom - list.clientHeight + 52;
    }
  }, [reading]);
  // A list that goes on below fades there.
  const look = useCallback(() => {
    const list = ref.current;
    list?.toggleAttribute(
      "data-more",
      list.scrollHeight - list.clientHeight - list.scrollTop > 4,
    );
  }, []);
  useLayoutEffect(look);
  useEffect(() => {
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(look);
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [look]);
  const shown = model.turns.some((turn) => turn.index === reading);
  const last = model.turns.at(-1);
  const silent =
    !rest && Boolean(over?.broke) && over.broke.index === last?.index;
  return (
    <nav
      className="turns"
      aria-label="Turns, use the arrow keys"
      // So many lines stay in sight, however long what stands above them is.
      style={{ "--n": Math.min(5, exchanges.length) }}
    >
      <div className="lh">
        <h3>Turns</h3>
        {!found && (
          <FigureHead figures={figures} figure={figure} onFigure={onFigure} />
        )}
      </div>
      {/* The arrows move between its buttons, one Tab stop for all of them. */}
      <ol
        ref={ref}
        className={model.of > 99 ? "far" : undefined}
        onKeyDown={onKeyDown}
        onScroll={look}
      >
        {model.turns.map((turn, k) => {
          const { index, n } = turn;
          const mine = over?.turns.get(index) ?? null;
          const { said, rest: others = [] } = under.get(index) ?? {};
          const message = said && turn.exchange.messages[said.at.message];
          const gap = gaps.get(index);
          return (
            <React.Fragment key={index}>
              {gap && <NotLoaded from={gap[0]} to={gap[1]} onLoad={onLoad} />}
              <li>
                <Line
                  turn={turn}
                  over={
                    mine && {
                      ...mine,
                      said: said && {
                        ...said,
                        further: (find(message.text, said.text)?.a ?? 0) > 3,
                      },
                    }
                  }
                  current={index === reading}
                  first={!shown && !k}
                  figure={figureOf(turn.exchange)}
                  found={found?.get(index) ?? 0}
                  searching={Boolean(found)}
                  choosing={Boolean(onChoose)}
                  onPress={onPress}
                />
              </li>
              {mine?.proof && (
                <li>
                  <CutTip>
                    <Press
                      className="tl qt pf"
                      tabIndex={-1}
                      data-go={n}
                      aria-label={`The tool call before that reply, ${mine.proof}`}
                      onClick={() => act.go(index, "reply")}
                    >
                      <span className="n">
                        <Iconify icon="solar:toolbox-linear" width={13} />
                      </span>
                      <span className="t">{mine.proof}</span>
                    </Press>
                  </CutTip>
                </li>
              )}
              {others.map((quote) => (
                <li key={quote.n}>
                  <CutTip>
                    <Press
                      className={`tl qt${isLong(quote, over.broke) ? " two" : ""}`}
                      data-v={quote.n}
                      data-to="words"
                      tabIndex={-1}
                      aria-label={`Quote ${quote.n}, ${WHO[quote.at.role]}, turn ${n}: ${tidy(quote.text)}`}
                      onClick={(event) =>
                        act.toWords(quote.n, { mouse: event.detail > 0 })
                      }
                    >
                      <span className="n">
                        <Square n={quote.n} red={quote.red} />
                      </span>
                      <span className="t">
                        <span className={`q${quote.red ? " red" : ""}`}>
                          {tidy(quote.text)}
                        </span>
                      </span>
                    </Press>
                  </CutTip>
                </li>
              ))}
            </React.Fragment>
          );
        })}
        {rest && <NotLoaded from={rest[0]} to={rest[1]} onLoad={onLoad} />}
        {silent && (
          <li className="tl skip">
            <span className="n" />
            <span className="t">Nothing came after.</span>
          </li>
        )}
      </ol>
    </nav>
  );
}
TurnList.propTypes = {
  exchanges: PropTypes.array.isRequired,
  loaded: PropTypes.array.isRequired,
  total: PropTypes.number,
  reading: PropTypes.number.isRequired,
  figure: PropTypes.oneOf(["duration", "cost", "tokens"]),
  onFigure: PropTypes.func.isRequired,
  found: PropTypes.instanceOf(Map),
  over: PropTypes.object,
  onGo: PropTypes.func.isRequired,
  onLoad: PropTypes.func.isRequired,
  onChoose: PropTypes.func,
};

const GAP = 26;
// The tooltips of this row: right under it stands the turn one reads.
const ABOVE = {
  arrow: true,
  placement: "top",
  enterDelay: 600,
  enterNextDelay: 600,
  disableInteractive: true,
};

/** One column: the turns as numbers, with the letters of their quotes. */
export function TurnRail({
  loaded,
  total,
  reading,
  found = null,
  over = null,
  onGo,
  onLoad,
  onChoose = null,
  children,
}) {
  const { model } = useReader();
  const ref = useRef(null);
  // The number one just pressed: its words are read below, and not once more in
  // its tooltip while the pointer rests there.
  const [gone, setGone] = useState(null);
  // How much room the row has is measured in the page. Until then no more is
  // drawn than a drawer can hold.
  const [room, setRoom] = useState(900);
  useLayoutEffect(() => {
    const list = ref.current;
    const measure = () => {
      if (list.clientWidth) setRoom(list.clientWidth);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(list);
    return () => observer.disconnect();
  }, []);
  // While one chooses only a press on a number is the choice: the arrows and
  // what leads to the turns that are left out still only go there.
  const go = (index, stay) => onGo(index, { stay });
  const onPress = onChoose ? (index) => onChoose(index) : go;
  const onKeyDown = useArrows(reading, go);
  const { gaps, rest } = gapsOf(loaded, total ?? model.of);
  const brokeAt = over?.brokeAt ?? null;
  const items = chooseTurns(model.turns, {
    cost: (turn) =>
      Math.max(28, String(turn.n).length * 7 + 12) +
      2 +
      18 * lettersOf(over?.turns.get(turn.index)).length +
      (turn.index === brokeAt ? 40 : 0),
    gap: GAP,
    room: room - (rest ? GAP : 0) - GAP * gaps.size,
    reading: reading + 1,
    stay: [
      ...(brokeAt === null ? [] : [brokeAt + 1]),
      ...(over?.quotes ?? []).flatMap((v) => (v.at ? [v.at.index + 1] : [])),
    ],
  });
  const shown = items.includes(reading + 1);
  const skip = (key, name, onClick) => (
    <li key={key}>
      <Tooltip title={name} {...ABOVE}>
        <Press
          className="skip"
          tabIndex={-1}
          aria-label={name}
          onClick={onClick}
        >
          …
        </Press>
      </Tooltip>
    </li>
  );
  const notLoaded = ([from, to]) =>
    skip(`load-${from}`, `Turns ${from} to ${to} are not loaded yet`, () =>
      onLoad(from - 1),
    );
  return (
    <nav className="rail" aria-label="Turns, use the arrow keys">
      <span className="lab" aria-hidden="true">
        Turn
      </span>
      {/* The arrows move between its buttons, one Tab stop for all of them. */}
      <ol ref={ref} onKeyDown={onKeyDown}>
        {items.map((n, k) => {
          if (n < 0) {
            return skip(n, gapName(model.turns, items, k), () => go(-n - 1));
          }
          const turn = model.at(n - 1);
          const mine = over?.turns.get(turn.index);
          const letters = lettersOf(mine);
          const gap = gaps.get(turn.index);
          return (
            <React.Fragment key={n}>
              {gap && notLoaded(gap)}
              <li>
                <Tooltip
                  title={gone === n ? "" : turn.says.slice(0, 110)}
                  {...ABOVE}
                >
                  <Press
                    className={[
                      mine?.tag?.red && "red",
                      found?.get(turn.index) > 0 && "has",
                      onChoose && "pick",
                    ]
                      .filter(Boolean)
                      .join(" ")}
                    data-go={n}
                    tabIndex={turn.index === reading || (!shown && !k) ? 0 : -1}
                    aria-current={turn.index === reading ? "true" : undefined}
                    aria-label={`${onChoose ? "It broke in turn" : "Turn"} ${n}${mine?.tag ? `, ${mine.tag.text}` : ""}${withQuotes(letters)}`}
                    onClick={(event) => {
                      setGone(n);
                      onPress(turn.index, event.detail === 0);
                    }}
                    onMouseLeave={() => setGone(null)}
                    onBlur={() => setGone(null)}
                  >
                    <span className="no1">{n}</span>
                    {turn.index === brokeAt && <em>broke</em>}
                    {letters.map((letter) => (
                      <Square
                        key={letter}
                        n={letter}
                        red={over.quotes.find((v) => v.n === letter)?.red}
                      />
                    ))}
                  </Press>
                </Tooltip>
              </li>
            </React.Fragment>
          );
        })}
        {rest && notLoaded(rest)}
      </ol>
      {children}
    </nav>
  );
}
TurnRail.propTypes = {
  loaded: PropTypes.array.isRequired,
  total: PropTypes.number,
  reading: PropTypes.number.isRequired,
  found: PropTypes.instanceOf(Map),
  over: PropTypes.object,
  onGo: PropTypes.func.isRequired,
  onLoad: PropTypes.func.isRequired,
  onChoose: PropTypes.func,
  // At its end: Fold or Show replies.
  children: PropTypes.node,
};
