import PropTypes from "prop-types";
import {
  Box,
  Link,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { scenarioTitle } from "../../_mock/scenarios";

/*
  A cost question's answer in Insights. It reads the run's metering — the
  same numbers as the Cost drawer — never figures estimated from trials, and
  links there for the full breakdown.
*/

const fmt = (n) => Math.round(n).toLocaleString();
const signed = (n) =>
  Math.round(n) === 0 ? "0" : `${n > 0 ? "+" : "−"}${fmt(Math.abs(n))}`;
const num = {
  textAlign: "right",
  fontVariantNumeric: "tabular-nums",
  whiteSpace: "nowrap",
};
const tableSx = {
  "& th, & td": { typography: "s2", py: 0.75, px: 1.5 },
  "& th": { color: "text.tertiary", whiteSpace: "nowrap" },
};

export default function CostAnswer({
  topic,
  cost,
  prev,
  runLabel,
  onOpenCost,
}) {
  if (!cost) return null;
  const link = onOpenCost && (
    <Link
      component="button"
      type="button"
      onClick={onOpenCost}
      sx={{ typography: "s2", mt: 1, display: "inline-block" }}
    >
      See the exact breakdown
    </Link>
  );

  if (topic === "compare" && prev) {
    const lines = [
      ["Simulation", cost.sim, prev.sim],
      ["Evaluations", cost.evalCredits, prev.evals],
      ["Failure analysis", cost.analysis?.credits || 0, prev.analysis || 0],
    ];
    const biggest = lines
      .map(([k, a, b]) => [k, a - b])
      .sort((x, y) => Math.abs(y[1]) - Math.abs(x[1]))[0];
    return (
      <Box>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {`${signed(cost.used - prev.credits)} credits, mostly ${biggest[0].toLowerCase()} (${signed(biggest[1])}).`}
        </Typography>
        <Table size="small" sx={{ ...tableSx, mt: 1 }}>
          <TableHead>
            <TableRow>
              <TableCell>Component</TableCell>
              <TableCell sx={num}>{runLabel}</TableCell>
              <TableCell sx={num}>{`Run ${prev.run.ordinal}`}</TableCell>
              <TableCell sx={num}>Change</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {lines.map(([k, a, b]) => (
              <TableRow key={k}>
                <TableCell>{k}</TableCell>
                <TableCell sx={num}>{fmt(a)}</TableCell>
                <TableCell sx={num}>{fmt(b)}</TableCell>
                <TableCell sx={num}>{signed(a - b)}</TableCell>
              </TableRow>
            ))}
            <TableRow>
              <TableCell>Calls charged</TableCell>
              <TableCell sx={num}>{fmt(cost.callsCharged)}</TableCell>
              <TableCell sx={num}>{fmt(prev.calls)}</TableCell>
              <TableCell sx={num}>
                {signed(cost.callsCharged - prev.calls)}
              </TableCell>
            </TableRow>
            <TableRow sx={{ "& td": { fontWeight: 600 } }}>
              <TableCell>Used</TableCell>
              <TableCell sx={num}>{fmt(cost.used)}</TableCell>
              <TableCell sx={num}>{fmt(prev.credits)}</TableCell>
              <TableCell sx={num}>{signed(cost.used - prev.credits)}</TableCell>
            </TableRow>
          </TableBody>
        </Table>
        {link}
      </Box>
    );
  }

  const top = cost.charged.slice(0, 5);
  const topSum = top.reduce((a, r) => a + r.credits, 0);
  return (
    <Box>
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        {`Top ${top.length} of ${fmt(cost.charged.length)} scenarios: ${fmt(topSum)} of ${fmt(cost.actual)} scenario credits (${Math.round((topSum / (cost.actual || 1)) * 100)}%).`}
      </Typography>
      <Table size="small" sx={{ ...tableSx, mt: 1 }}>
        <TableHead>
          <TableRow>
            <TableCell>Scenario</TableCell>
            <TableCell sx={num}>Calls</TableCell>
            <TableCell sx={num}>Credits</TableCell>
            <TableCell sx={num}>Share</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {top.map((r) => (
            <TableRow key={r.task.id}>
              <TableCell sx={{ maxWidth: 0, width: "100%" }}>
                <Typography noWrap sx={{ typography: "s2" }}>
                  {[scenarioTitle(r.task.title), r.task.persona?.name]
                    .filter(Boolean)
                    .join(" · ")}
                </Typography>
              </TableCell>
              <TableCell sx={num}>{fmt(r.samples)}</TableCell>
              <TableCell sx={num}>{fmt(r.credits)}</TableCell>
              <TableCell sx={num}>
                {`${Math.round((r.credits / (cost.actual || 1)) * 100)}%`}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {link}
    </Box>
  );
}
CostAnswer.propTypes = {
  topic: PropTypes.oneOf(["top", "compare"]).isRequired,
  cost: PropTypes.object,
  prev: PropTypes.object,
  runLabel: PropTypes.string,
  onOpenCost: PropTypes.func,
};
