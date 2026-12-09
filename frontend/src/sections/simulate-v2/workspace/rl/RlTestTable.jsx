import PropTypes from "prop-types";
import {
  Box,
  Button,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { STARTING_POINT } from "../../_mock/rlRuns";
import { NoModelAddress, TextLink } from "./RlParts";
import {
  CELL_SX,
  NUM_SX,
  TABLE_SX,
  deltaColor,
  flashSx,
  pctText,
  ptsText,
} from "./rlFormat";

/* The exam: each version scored on the test split, against the one before.
   Use a version only if it beats the last one. */
const VERDICT = {
  better: { label: "Better", color: "status.success.fg" },
  worse: { label: "Worse · keep the last one", color: "status.danger.fg" },
  close: { label: "Too close to call", color: "text.secondary" },
  same: { label: "No change", color: "text.tertiary" },
  first: { label: "First score", color: "text.tertiary" },
  /* No test score, and why. */
  training: { label: "Training", color: "text.tertiary" },
  cancelled: { label: "Cancelled", color: "text.tertiary" },
};

/* A test run going on in its row: Testing, and the seconds left. */
function Testing({ endsAt, now }) {
  const left = Math.max(1, Math.ceil((endsAt - now) / 1000));
  return (
    <Stack direction="row" alignItems="center" spacing={0.75}>
      <Box
        sx={{
          width: 10,
          height: 10,
          borderRadius: "50%",
          border: 1.5,
          borderColor: "divider",
          borderTopColor: "text.secondary",
          "@keyframes rl-test-spin": { to: { transform: "rotate(360deg)" } },
          animation: "rl-test-spin 0.9s linear infinite",
        }}
      />
      <Box component="span" sx={{ color: "text.primary" }}>
        Testing
      </Box>
      <Box
        component="span"
        sx={{ color: "text.tertiary", fontVariantNumeric: "tabular-nums" }}
      >
        {`· ${left}s left`}
      </Box>
    </Stack>
  );
}
Testing.propTypes = {
  endsAt: PropTypes.number.isRequired,
  now: PropTypes.number.isRequired,
};

export default function RlTestTable({
  rows,
  onScore,
  now,
  flash,
  baseline,
  onOpenRun,
}) {
  return (
    <Box>
      <Typography sx={{ typography: "s1", fontWeight: 600 }}>
        Test split
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 1 }}>
        A normal run of the test split. Use a version only if it beats the last
        one.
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
          {baseline && (
            <TableRow>
              <TableCell sx={{ ...CELL_SX, color: "text.primary" }}>
                {STARTING_POINT}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {pctText(baseline.rate)}
                <Box component="span" sx={{ color: "text.tertiary", ml: 0.75 }}>
                  {`${baseline.passed}/${baseline.total}`}
                </Box>
              </TableCell>
              <TableCell sx={CELL_SX}>—</TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.tertiary" }}>
                —
              </TableCell>
              <TableCell sx={{ ...CELL_SX, color: "text.tertiary" }}>
                Before training
              </TableCell>
            </TableRow>
          )}
          {rows.map(
            ({ run, result, prev, delta, verdict, endsAt, shortcut }) => (
              <TableRow
                key={run.id}
                sx={flash && verdict === "pending" ? flashSx : null}
              >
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
                <TableCell sx={{
                    ...NUM_SX,
                    color:
                      verdict === "close"
                        ? "text.secondary"
                        : deltaColor(delta),
                  }}>
                  {ptsText(delta) || "—"}
                </TableCell>
                <TableCell sx={CELL_SX}>
                  {verdict === "testing" ? (
                    <Testing endsAt={endsAt} now={now || Date.now()} />
                  ) : verdict === "pending" && run.way === "model" ? (
                    <NoModelAddress />
                  ) : verdict === "pending" ? (
                    onScore && (
                      <Button
                        size="small"
                        variant="outlined"
                        onClick={() => onScore(run)}
                        sx={{ color: "text.primary", borderColor: "divider" }}
                      >
                        Run held-out test
                      </Button>
                    )
                  ) : (
                    <Box
                      component="span"
                      sx={{
                        color: VERDICT[verdict].color,
                        fontWeight:
                          verdict === "better" || verdict === "worse"
                            ? 600
                            : 400,
                      }}
                    >
                      {VERDICT[verdict].label}
                    </Box>
                  )}
                  {shortcut && (
                    <Stack direction="row" alignItems="center" spacing={0.5}>
                      <Iconify
                        icon="solar:danger-triangle-linear"
                        width={14}
                        sx={{ color: "status.warning.fg", flexShrink: 0 }}
                      />
                      <Typography sx={{ typography: "s3" }}>
                        {
                          "Practice rose but test didn't. The model may have found a shortcut. "
                        }
                        {onOpenRun && (
                          <TextLink
                            onClick={() => onOpenRun(run)}
                            sx={{ typography: "s3" }}
                          >
                            Read a few passing attempts.
                          </TextLink>
                        )}
                      </Typography>
                    </Stack>
                  )}
                </TableCell>
              </TableRow>
            ),
          )}
        </TableBody>
      </Table>
    </Box>
  );
}
RlTestTable.propTypes = {
  rows: PropTypes.array.isRequired,
  /* Records a test run for a finished agent run; null for a read-only viewer. */
  onScore: PropTypes.func,
  /* The clock the Testing rows count down against. */
  now: PropTypes.number,
  /* Flash the rows still waiting for a score (a link pointed here). */
  flash: PropTypes.bool,
  /* The starting score on test (baselineOf): the first row. */
  baseline: PropTypes.object,
  /* Opens a run, for the shortcut warning's link. */
  onOpenRun: PropTypes.func,
};
