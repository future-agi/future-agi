import PropTypes from "prop-types";
import { cellBad } from "./compareUtils";
import { CH, SVG_TYPE, cut } from "./sequenceLayout";

/*
  One trial's step in a compared row, at height y in its colour: an arrow for a message or hand-off (dashed for a
  reply), a loop on the calling lane for a tool call. A problem draws red.
*/
export default function CompareStep({ r, cell, y, base, mk, X, svgW, gut, c }) {
  const bad = cellBad(cell);
  const col = bad ? c.bad : base;
  const x1 = X[r.from];
  if (r.kind !== "tool_call") {
    const x2 = X[r.to];
    const dir = x2 > x1 ? 1 : -1;
    return (
      <line
        x1={x1}
        y1={y}
        x2={x2 - dir * 3}
        y2={y}
        stroke={col}
        strokeWidth="1.5"
        strokeDasharray={r.kind === "reply" ? "4 3" : undefined}
        markerEnd={`url(#${bad ? "cq-bad" : mk})`}
      />
    );
  }
  // The loop and name sit right of the lane, or left of it when the right edge is too close, never over a lane head.
  const right = svgW - x1 - 28;
  const left = right < r.tool.length * CH && x1 - gut - 28 > right;
  const name = cut(
    r.tool,
    Math.floor(Math.max(left ? x1 - gut - 28 : right, 80) / CH),
  );
  return (
    <g>
      <path
        d={
          left
            ? `M${x1},${y - 5} h-12 a5,5 0 0 0 0,10 h9`
            : `M${x1},${y - 5} h12 a5,5 0 0 1 0,10 h-9`
        }
        fill="none"
        stroke={col}
        strokeWidth="1.3"
      />
      <text
        x={left ? x1 - 22 : x1 + 22}
        y={y + 4}
        textAnchor={left ? "end" : "start"}
        fontSize={SVG_TYPE.sm}
        fill={col}
        fontFamily={SVG_TYPE.mono}
      >
        {name}
      </text>
    </g>
  );
}

CompareStep.propTypes = {
  // The row from `compareRowsOf`: its kind, lanes and tool.
  r: PropTypes.object.isRequired,
  // This trial's cell in the row.
  cell: PropTypes.object.isRequired,
  y: PropTypes.number.isRequired,
  base: PropTypes.string.isRequired,
  // The arrowhead marker id for this trial's colour.
  mk: PropTypes.string.isRequired,
  X: PropTypes.object.isRequired,
  svgW: PropTypes.number.isRequired,
  gut: PropTypes.number.isRequired,
  c: PropTypes.object.isRequired,
};
