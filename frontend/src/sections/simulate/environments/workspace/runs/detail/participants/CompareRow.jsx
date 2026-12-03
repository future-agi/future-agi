import PropTypes from "prop-types";
import { TRIAL_COMPARE_COPY as C } from "../callTraces.constants";
import { cellBad, cellWords } from "./compareUtils";
import { SVG_TYPE, onEnter } from "./sequenceLayout";
import CompareStep from "./CompareStep";

/*
  One compared row, drawn at its place in the full list and moved by dy to where it shows: its tint (shaded when the
  trials went differently, grey when it can't be told), each trial's end in the gutter and each trial's own step.
  A row trial A took opens that step; every row is named by who did what and how each trial ended there.
*/
export default function CompareRow({
  r,
  dy,
  pair,
  what,
  X,
  svgW,
  gut,
  c,
  onPick,
}) {
  const [a, b] = pair;
  const y = r.top + r.h / 2;
  const drawn = { r, X, svgW, gut, c };
  const open = r.a.step !== null;
  const tint =
    r.same === false ? c.tint : r.same === null ? c.unknown : "transparent";
  const label = C.row(what, a, cellWords(r.a), b, cellWords(r.b), open);
  return (
    <g
      data-testid="compare-row"
      data-same={String(r.same)}
      style={{
        transform: `translateY(${dy}px)`,
        cursor: open ? "pointer" : "default",
      }}
      {...(open
        ? {
            role: "button",
            tabIndex: 0,
            "aria-label": label,
            onClick: () => onPick(r.a.step),
            onKeyDown: onEnter(() => onPick(r.a.step)),
          }
        : { role: "img", "aria-label": label })}
    >
      <rect x={0} y={r.top} width={svgW} height={r.h} fill={tint} />
      {/* Where hover and keyboard focus show, as on the call diagram's rows. */}
      <rect
        className="hit"
        x={0.75}
        y={r.top + 0.75}
        width={svgW - 1.5}
        height={r.h - 1.5}
        rx={4}
        fill="transparent"
      />
      <text
        x={14}
        y={y + 4}
        fontSize={SVG_TYPE.sm}
        fill={cellBad(r.a) ? c.bad : c.muted}
      >
        {cellWords(r.a)}
      </text>
      <text
        x={90}
        y={y + 4}
        fontSize={SVG_TYPE.sm}
        fill={cellBad(r.b) ? c.bad : c.accent}
      >
        {cellWords(r.b)}
      </text>
      {r.differs === "input" && (
        <text x={14} y={y + 20} fontSize={SVG_TYPE.sm} fill={c.warn}>
          {C.differentInput}
        </text>
      )}
      {r.a.count > 0 && (
        <CompareStep
          {...drawn}
          cell={r.a}
          y={r.two ? y - 10 : y}
          base={c.fg}
          mk="cq-fg"
        />
      )}
      {r.b.count > 0 && (r.two || r.a.count === 0) && (
        <CompareStep
          {...drawn}
          cell={r.b}
          y={r.two ? y + 12 : y}
          base={c.accent}
          mk="cq-acc"
        />
      )}
    </g>
  );
}

CompareRow.propTypes = {
  // The row from `compareRowsOf` with its top, height and whether it draws two steps.
  r: PropTypes.object.isRequired,
  // How far it moves from its place in the full list to where it shows.
  dy: PropTypes.number.isRequired,
  pair: PropTypes.arrayOf(PropTypes.number).isRequired,
  // Who did what, for its name: "Escalations to Shipping specialist".
  what: PropTypes.string.isRequired,
  X: PropTypes.object.isRequired,
  svgW: PropTypes.number.isRequired,
  gut: PropTypes.number.isRequired,
  // The panel's colours.
  c: PropTypes.object.isRequired,
  onPick: PropTypes.func.isRequired,
};
