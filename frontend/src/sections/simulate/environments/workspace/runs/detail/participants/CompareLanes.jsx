import PropTypes from "prop-types";
import { SVG_TYPE, cut } from "./sequenceLayout";

/* The compared trials' lanes: each party's line down the panel under its named head. */
export default function CompareLanes({ lanes, X, headW, height, c }) {
  return lanes.map((l) => (
    <g key={l.id}>
      <line
        x1={X[l.id]}
        y1={52}
        x2={X[l.id]}
        y2={height - 4}
        stroke={c.line}
        strokeWidth="1.2"
      />
      <rect
        x={X[l.id] - headW / 2}
        y={10}
        width={headW}
        height={40}
        rx={6}
        fill={c.paper}
        stroke={c.line}
      />
      <text
        x={X[l.id]}
        y={27}
        textAnchor="middle"
        fontSize={SVG_TYPE.md}
        fontWeight="600"
        fill={c.fg}
      >
        {cut(l.name, Math.floor((headW - 12) / 6.6))}
      </text>
      <text
        x={X[l.id]}
        y={42}
        textAnchor="middle"
        fontSize={SVG_TYPE.sm}
        fill={c.muted}
      >
        {cut(l.role, Math.floor((headW - 12) / 5.8))}
      </text>
    </g>
  ));
}

CompareLanes.propTypes = {
  lanes: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      role: PropTypes.string,
    }),
  ).isRequired,
  // Each lane's x position, by lane id.
  X: PropTypes.object.isRequired,
  headW: PropTypes.number.isRequired,
  height: PropTypes.number.isRequired,
  // The panel's colours (`coloursOf`).
  c: PropTypes.object.isRequired,
};
