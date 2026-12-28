import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { firstTurns, readConversation, turnsAt } from "../conversationModel";
import { ReaderContext } from "../readerContext";
import ReaderTurn, { Run } from "../ReaderTurn";
import TurnList from "../TurnList";
import useReaderPlace from "../useReaderPlace";

// The turns of a conversation as the screen puts them together, without its
// bar, its search or anything else around them: for the tests of the parts in
// this folder. `at` hands out what moves the words.

const theme = createTheme({ palette: palette("light"), typography });

/** One conversation. `over` is what is laid over the words, `home` the number
 * of the turn it opens at. */
export function Talk({
  exchanges,
  total = null,
  over = null,
  soft = null,
  home = null,
  wide = true,
  shares = false,
  kept = {},
  say = () => {},
  onTurn = () => {},
  at = {},
}) {
  const root = useRef(null);
  const was = useRef(null);
  const model = useMemo(() => {
    was.current = readConversation(exchanges, { total, was: was.current });
    return was.current;
  }, [exchanges, total]);
  const { turns } = model;
  const [shown, setShown] = useState(
    () => kept.shown ?? new Set(firstTurns(turns, home, wide)),
  );
  kept.shown = shown;
  const [open, setOpen] = useState(
    () =>
      kept.open ??
      new Set(
        turns.map((turn) => turn.n).filter((n) => home === null || n === home),
      ),
  );
  const [calls, setCalls] = useState(() => new Set());
  kept.open = open;
  const put = (n, on) =>
    setOpen((old) => {
      const next = new Set(old);
      if (on) next.add(n);
      else next.delete(n);
      return next;
    });
  const place = useReaderPlace({
    root,
    wide,
    turns,
    shown,
    setShown,
    home,
    over,
    openTurn: (n) => put(n, true),
    kept,
    say,
  });
  const newest = useRef(null);
  newest.current = place;
  const act = useMemo(
    () => ({
      go: (...args) => newest.current.go(...args),
      toWords: (...args) => newest.current.toWords(...args),
      toClaim: (...args) => newest.current.toClaim(...args),
    }),
    [],
  );
  const shared = useMemo(
    () => ({ model, wide, rows: place.rows, act }),
    [model, wide, place.rows, act],
  );
  const every = turns.every((turn) => open.has(turn.n));
  Object.assign(at, place, {
    toggleAll: () =>
      place.keep(() => {
        setOpen(
          new Set(every ? [home].filter(Boolean) : turns.map((x) => x.n)),
        );
        setShown(new Set(turnsAt(turns, home, place.reading + 1)));
      }),
  });

  const rows = [];
  turns.forEach((turn, k) => {
    if (shown.has(turn.n)) {
      const { index } = turn;
      rows.push(
        <ReaderTurn
          key={index}
          exchange={turn.exchange}
          open={open.has(turn.n)}
          over={over?.turns.get(index) ?? null}
          soft={soft?.has(index) ?? false}
          home={turn.n === home}
          prior={turn.n === home - 1}
          current={index === place.reading}
          shares={shares}
          callsOpen={calls.has(index)}
          calls={calls.has(index) ? turn.exchange.calls ?? null : null}
          onOpen={(on) => put(turn.n, on)}
          onCalls={(on) =>
            setCalls((old) => {
              const next = new Set(old);
              if (on) next.add(index);
              else next.delete(index);
              return next;
            })
          }
          onOpenTrace={() => onTurn("trace", index)}
          onCopyLink={() => onTurn("link", index)}
        />,
      );
      return;
    }
    if (k > 0 && !shown.has(turns[k - 1].n)) return;
    let last = k;
    while (last + 1 < turns.length && !shown.has(turns[last + 1].n)) last += 1;
    let where = "between";
    if (last === turns.length - 1) where = "after";
    else if (!k) where = "before";
    rows.push(
      <Run
        key={`run-${turn.n}`}
        from={turn.n}
        to={turns[last].n}
        place={where}
        over={over}
        onShow={(a, b) =>
          place.keep(() =>
            setShown((old) => {
              const next = new Set(old);
              for (let n = a; n <= b; n += 1) next.add(n);
              return next;
            }),
          )
        }
      />,
    );
  });
  return (
    <ReaderContext.Provider value={shared}>
      <div ref={root} className="reader" data-wide={wide ? "" : undefined}>
        <div className="sheet">
          <TurnList
            exchanges={exchanges}
            loaded={[[0, exchanges.length - 1]]}
            total={total}
            reading={place.reading}
            figure={null}
            onFigure={() => {}}
            found={null}
            over={over}
            onGo={(index, options) => place.go(index, undefined, options)}
            onLoad={() => {}}
          />
          <div className="talk" tabIndex={-1}>
            <div className="col">{rows}</div>
          </div>
        </div>
      </div>
    </ReaderContext.Provider>
  );
}
Talk.propTypes = {
  exchanges: PropTypes.array.isRequired,
  total: PropTypes.number,
  over: PropTypes.object,
  soft: PropTypes.instanceOf(Set),
  home: PropTypes.number,
  wide: PropTypes.bool,
  shares: PropTypes.bool,
  kept: PropTypes.object,
  say: PropTypes.func,
  onTurn: PropTypes.func,
  at: PropTypes.object,
};

/** The product's own colours and letters around it. */
export const Themed = ({ children }) => (
  <ThemeProvider theme={theme}>{children}</ThemeProvider>
);
Themed.propTypes = { children: PropTypes.node };
