import PropTypes from "prop-types";
import { Box, Tooltip } from "@mui/material";
import { RL_RUNS_COPY, pct } from "./rlCopy";

const COPY = RL_RUNS_COPY.heldOut;

const Muted = ({ children, title = "" }) => (
  <Tooltip arrow title={title}>
    <Box component="span" sx={{ color: "text.tertiary" }}>
      {children}
    </Box>
  </Tooltip>
);
Muted.propTypes = { children: PropTypes.node, title: PropTypes.string };

// A test running says only Testing, no progress, as dev's runs read does.
function Testing() {
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "center", gap: 0.75 }}
    >
      <Box
        component="span"
        sx={{
          width: 6,
          height: 6,
          borderRadius: "50%",
          bgcolor: "text.secondary",
          "@keyframes rl-testing": { "50%": { opacity: 0.3 } },
          animation: "rl-testing 1.6s ease-in-out infinite",
          "@media (prefers-reduced-motion: reduce)": { animation: "none" },
        }}
      />
      <Box component="span" sx={{ color: "text.primary" }}>
        {COPY.testing}
      </Box>
    </Box>
  );
}

// A 95% range for passed of total (Wilson), as dev's ci95.
const rangeOf = (passed, total) => {
  if (!total) return null;
  const z = 1.96;
  const p = passed / total;
  const d = 1 + (z * z) / total;
  const centre = (p + (z * z) / (2 * total)) / d;
  const half =
    (z * Math.sqrt((p * (1 - p)) / total + (z * z) / (4 * total * total))) / d;
  return [Math.max(0, centre - half), Math.min(1, centre + half)];
};

/*
  A run's latest held-out test, as dev shows it: the score (its 95% range on
  hover), Testing while it runs, or Not scored. Held-out starts from the
  trainer, not from here. `test` is the run's testResultsOf row.
*/
export default function RlHeldOutCell({ run, test = null }) {
  if (run.untagged) return <Muted>—</Muted>;
  if (test?.verdict === "testing") return <Testing />;
  const result = test?.result;
  if (!result) {
    if (run.status === "Running")
      return <Muted title={COPY.stillTraining}>—</Muted>;
    if (run.status === "Cancelled")
      return <Muted title={COPY.cancelled}>—</Muted>;
    return <Muted>{COPY.notScored}</Muted>;
  }
  const range = rangeOf(result.passed, result.total);
  return (
    <Tooltip arrow title={range ? COPY.range(range) : ""}>
      <Box component="span" sx={{ color: "text.primary" }}>
        {pct(result.rate)}
      </Box>
    </Tooltip>
  );
}
RlHeldOutCell.propTypes = {
  run: PropTypes.object.isRequired,
  /* testResultsOf's row for this run: { verdict, result: { rate, passed, total } } */
  test: PropTypes.object,
};
