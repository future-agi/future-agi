import PropTypes from "prop-types";
import Typography from "@mui/material/Typography";

import SeePlans from "../components/SeePlans";
import { limitLine } from "../lib/runningLimit";

const boxes = (count) => `${count} running sandbox${count === 1 ? "" : "es"}`;

/**
 * "You can see 1 running sandbox. This workspace can run 10 at once. Agent
 * runs (1) don't count." A member sees only their own sandboxes, so the count
 * says "you can see", never "this workspace has". `active` is null while there
 * is nothing to count, `limit` while it is not known (lib/runningLimit.js).
 * `running` is how many run in all, said when it is more than can be seen.
 */
export default function RunningLine({ active, runs, limit, running }) {
  const isPlan = limit?.by === "plan";
  const counted = active !== null;
  // What a plan counts is more than this page knows: runs are only named.
  const seen =
    isPlan && runs > 0
      ? `${boxes(active)}, agent runs not counted (${runs})`
      : boxes(active);
  return (
    <Typography
      typography="s2"
      color="text.secondary"
      data-testid="sandboxes-active-count"
    >
      {[
        counted && `You can see ${seen}.`,
        limit && limitLine(limit),
        limit &&
          running > (active ?? 0) &&
          `${running} ${running === 1 ? "is" : "are"} running now.`,
        counted && !isPlan && runs > 0 && `Agent runs (${runs}) don't count.`,
      ]
        .filter(Boolean)
        .join(" ")}
      {isPlan && <SeePlans testId="sandboxes-see-plans" />}
    </Typography>
  );
}

RunningLine.propTypes = {
  active: PropTypes.number,
  runs: PropTypes.number.isRequired,
  running: PropTypes.number,
  limit: PropTypes.shape({ max: PropTypes.number, by: PropTypes.string }),
};
