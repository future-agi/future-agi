import PropTypes from "prop-types";
import { Fragment } from "react";
import { Typography } from "@mui/material";

import { SCENARIO_RESULT_META } from "./runs.constants";

const ORDER = ["passed", "flaky", "failed", "running", "not_scored"];
const noun = (n, unit = "scenario") => {
  const base = unit === "task" ? "task" : "scenario";
  return `${n} ${base}${n === 1 ? "" : "s"}`;
};
const colorOf = (id) => {
  const { role } = SCENARIO_RESULT_META[id];
  return role === "neutral" ? "text.subtitle" : `status.${role}.fg`;
};

/**
 * A group's scenarios (or benchmark tasks) by result, always naming the unit:
 * "1 scenario failed", "4 tasks passed", "3 scenarios: 2 flaky · 1 failed".
 * @param {{ counts: Object<string, number>, unit?: "scenario" | "task" }} props
 */
export default function ScenarioCounts({ counts, unit = "scenario" }) {
  const parts = ORDER.filter((id) => counts?.[id] > 0);
  if (!parts.length) return null;
  const total = parts.reduce((sum, id) => sum + counts[id], 0);
  const word = (id) => SCENARIO_RESULT_META[id].label.toLowerCase();
  const textSx = { typography: "s2", whiteSpace: "nowrap", flexShrink: 0 };

  if (parts.length === 1) {
    const [only] = parts;
    return (
      <Typography noWrap sx={{ ...textSx, color: colorOf(only) }}>
        {`${noun(total, unit)} ${word(only)}`}
      </Typography>
    );
  }
  return (
    <Typography noWrap sx={{ ...textSx, color: "text.subtitle" }}>
      {`${noun(total, unit)}: `}
      {parts.map((id, i) => (
        <Fragment key={id}>
          {i > 0 && " · "}
          <Typography component="span" sx={{ ...textSx, color: colorOf(id) }}>
            {`${counts[id]} ${word(id)}`}
          </Typography>
        </Fragment>
      ))}
    </Typography>
  );
}
ScenarioCounts.propTypes = {
  counts: PropTypes.object,
  unit: PropTypes.oneOf(["scenario", "task"]),
};
