import PropTypes from "prop-types";
import {
  Box,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { clickable, focusRing } from "../../components/clickable";
import { RL_WAYS } from "../../_mock/rlRuns";
import { Sparkline } from "./RlParts";
import { CELL_SX, NUM_SX, TABLE_SX, dateTimeText, pctText } from "./rlFormat";

/* The training runs that came back: one row each, newest first. */
export default function RlRunsTable({ runs, onOpen }) {
  return (
    <Table size="small" sx={TABLE_SX}>
      <TableHead>
        <TableRow>
          <TableCell>Run</TableCell>
          <TableCell>Way in</TableCell>
          <TableCell>Started</TableCell>
          <TableCell sx={{ textAlign: "right" }}>Attempts</TableCell>
          <TableCell sx={{ textAlign: "right" }}>Pass rate</TableCell>
          <TableCell>Trend</TableCell>
          <TableCell sx={{ textAlign: "right" }}>Not scored</TableCell>
          <TableCell sx={{ textAlign: "right" }}>Credits</TableCell>
          <TableCell>Status</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {runs.map((r) => (
          <TableRow
            key={r.id}
            hover
            {...clickable(() => onOpen(r.id), {
              label: `Open ${r.name}`,
            })}
            sx={{ cursor: "pointer", ...focusRing }}
          >
            <TableCell
              sx={{
                typography: "s2",
                fontWeight: 500,
                color: "text.primary",
                whiteSpace: "nowrap",
              }}
            >
              {r.name}
            </TableCell>
            <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
              {RL_WAYS[r.way]}
            </TableCell>
            <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
              {dateTimeText(r.startedAt)}
            </TableCell>
            <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
              {r.attemptCount.toLocaleString()}
            </TableCell>
            <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
              <Box component="span" sx={{ color: "text.primary" }}>
                {pctText(r.passRate)}
              </Box>
              <Typography
                component="span"
                sx={{ typography: "s3", color: "text.tertiary", ml: 0.75 }}
              >
                {`${r.passed}/${r.scored}`}
              </Typography>
            </TableCell>
            <TableCell>
              <Sparkline series={r.series} />
            </TableCell>
            <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
              {r.notScored}
            </TableCell>
            <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
              {r.credits.toLocaleString()}
            </TableCell>
            <TableCell>
              <StatusBadge status={r.status} label={r.status} />
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
RlRunsTable.propTypes = {
  runs: PropTypes.array.isRequired,
  onOpen: PropTypes.func.isRequired,
};
