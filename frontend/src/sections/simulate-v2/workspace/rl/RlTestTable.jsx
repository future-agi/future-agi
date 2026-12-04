import PropTypes from "prop-types";
import {
  Box,
  Button,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import {
  CELL_SX,
  NUM_SX,
  TABLE_SX,
  deltaColor,
  pctText,
  ptsText,
} from "./rlFormat";

/* The exam: each version scored on the test split, against the one before.
   Use a version only if it beats the last one. */
const VERDICT = {
  better: { label: "Better", color: "status.success.fg" },
  worse: { label: "Worse · keep the last one", color: "status.danger.fg" },
  same: { label: "No change", color: "text.tertiary" },
  first: { label: "First score", color: "text.tertiary" },
};

export default function RlTestTable({ rows, onRunTest }) {
  return (
    <Box>
      <Typography sx={{ typography: "s1", fontWeight: 600 }}>
        Test split
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 1 }}>
        Scored as a normal run. Use a version only if it beats the last one.
      </Typography>
      <Table size="small" sx={TABLE_SX}>
        <TableHead>
          <TableRow>
            <TableCell>Run</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Test pass</TableCell>
            <TableCell>Against</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Change</TableCell>
            <TableCell>Result</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map(({ run, result, prev, delta, verdict }) => (
            <TableRow key={run.id}>
              <TableCell sx={{ ...CELL_SX, color: "text.primary" }}>
                {run.name}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {result ? (
                  <>
                    {pctText(result.rate)}
                    <Box
                      component="span"
                      sx={{ color: "text.tertiary", ml: 0.75 }}
                    >
                      {`${result.passed}/${result.total}`}
                    </Box>
                  </>
                ) : (
                  "—"
                )}
              </TableCell>
              <TableCell sx={CELL_SX}>
                {result && prev ? prev.name : "—"}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: deltaColor(delta) }}>
                {ptsText(delta) || "—"}
              </TableCell>
              <TableCell sx={CELL_SX}>
                {verdict === "pending" ? (
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={onRunTest}
                    sx={{ color: "text.primary", borderColor: "divider" }}
                  >
                    Run test split
                  </Button>
                ) : (
                  <Box
                    component="span"
                    sx={{
                      color: VERDICT[verdict].color,
                      fontWeight:
                        verdict === "better" || verdict === "worse" ? 600 : 400,
                    }}
                  >
                    {VERDICT[verdict].label}
                  </Box>
                )}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}
RlTestTable.propTypes = {
  rows: PropTypes.array.isRequired,
  onRunTest: PropTypes.func.isRequired,
};
