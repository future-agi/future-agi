import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { Legend, StackedBar } from "src/sections/projects/Insights/parts";

// A topic's sessions as one bar: its length is the sessions, its fill the
// outcomes. A lens that records no outcomes draws a plain bar.

const OUTCOMES = [
  ["resolved", "Resolved", (s) => s.success.solid],
  ["partial", "Partly", (s) => s.success.border],
  ["escalated", "Escalated", (s) => s.warning.solid],
  ["unresolved", "Unresolved", (s) => s.danger.solid],
];

function segments(theme, topic) {
  const { status } = theme.palette;
  const parts = OUTCOMES.map(([id, name, color]) => ({
    id,
    name,
    color: color(status),
    count: topic.outcomes?.[id] ?? 0,
  }));
  const rest = topic.sessions - parts.reduce((sum, p) => sum + p.count, 0);
  parts.push({
    id: "rest",
    name: topic.outcomes ? "Unclear" : "Sessions",
    color: status.neutral.border,
    count: Math.max(0, rest),
  });
  return parts.map((p) => ({ ...p, share: p.count / (topic.sessions || 1) }));
}

/** The outcomes of all topics, one swatch and share each. */
export function OutcomeLegend({ topics }) {
  const theme = useTheme();
  const total = { sessions: 0, outcomes: {} };
  topics.forEach((topic) => {
    total.sessions += topic.sessions;
    OUTCOMES.forEach(([id]) => {
      total.outcomes[id] =
        (total.outcomes[id] ?? 0) + (topic.outcomes?.[id] ?? 0);
    });
  });
  return <Legend dense segments={segments(theme, total).slice(0, 4)} />;
}

OutcomeLegend.propTypes = { topics: PropTypes.array.isRequired };

export default function OutcomeBar({ topic, max }) {
  const theme = useTheme();
  return (
    <Box sx={{ width: `${(100 * topic.sessions) / max}%`, minWidth: 8 }}>
      <StackedBar height={10} segments={segments(theme, topic)} />
    </Box>
  );
}

OutcomeBar.propTypes = {
  topic: PropTypes.object.isRequired,
  max: PropTypes.number.isRequired,
};
