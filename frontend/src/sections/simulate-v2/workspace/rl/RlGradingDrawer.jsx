import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import {
  CHECKS_STAY_ON_OUR_SIDE,
  GRADING_SAMPLES,
  gradingSampleOf,
} from "../../_mock/rlGrading";
import { CELL_SX, TABLE_SX } from "./rlFormat";
import { benchGraderOf } from "../../_mock/rlBenchmark";

/* Why this grade, in a few words. */
const gradeWhy = (sample, bench) => {
  const n = sample.rules.length;
  if (bench && sample.grade !== "Not scored")
    return `${bench.name}'s grader ${sample.grade === "Pass" ? "passed" : "failed"} it`;
  if (sample.grade === "Pass") return `all ${n} pass rules held`;
  if (sample.grade === "Fail") {
    const failed = sample.rules.filter((r) => r.state === "failed").length;
    return `${failed} of ${n} pass rules failed`;
  }
  return "the grader couldn't finish, so no rule was checked";
};

const STATE = {
  held: { label: "held", color: "status.success.fg" },
  failed: { label: "failed", color: "status.danger.fg" },
  unchecked: { label: "not checked", color: "text.tertiary" },
};

/* A key-value row of the result summary. */
const Line = ({ k, children, last }) => (
  <Stack
    direction="row"
    alignItems="center"
    sx={{
      px: 1.5,
      minHeight: 36,
      borderBottom: last ? 0 : 1,
      borderColor: "divider",
    }}
  >
    <Typography
      sx={{
        typography: "s2",
        color: "text.secondary",
        width: 200,
        flexShrink: 0,
      }}
    >
      {k}
    </Typography>
    <Typography sx={{ typography: "s2", minWidth: 0 }}>{children}</Typography>
  </Stack>
);
Line.propTypes = {
  k: PropTypes.node,
  children: PropTypes.node,
  last: PropTypes.bool,
};

const GRADE_COLOR = {
  Pass: "status.success.fg",
  Fail: "status.danger.fg",
  "Not scored": "text.tertiary",
};

/*
  How grading works: one sample attempt from a train scenario. The grade and
  the reward first, then each pass rule and its result. The trainer gets the
  reward and each rule's name and result, never the reason or the evidence.
*/
export default function RlGradingDrawer({ open, onClose, env, envState }) {
  const [mode, setMode] = useState("pass");
  const bench = benchGraderOf(env);
  const ours = gradingSampleOf(env, envState, mode);
  /* A public benchmark: one check, its own grader's verdict. */
  const sample = bench
    ? {
        title: ours?.title || "a train task",
        rules: [
          {
            id: "grader",
            text: bench.grader,
            by: bench.pin ? `${bench.name} @ ${bench.pin}` : bench.name,
            state:
              mode === "unscored"
                ? "unchecked"
                : mode === "fail"
                  ? "failed"
                  : "held",
          },
        ],
        grade:
          mode === "pass" ? "Pass" : mode === "fail" ? "Fail" : "Not scored",
        reward: mode === "pass" ? 1 : mode === "fail" ? 0 : null,
        rewardVersion: ours?.rewardVersion || "v1",
      }
    : ours;
  const rewardText = sample?.reward == null ? "None" : String(sample.reward);
  /* A failed rule reads first. */
  const rulesInOrder = sample
    ? [...sample.rules].sort(
        (a, b) =>
          (a.state === "failed" ? -1 : 0) - (b.state === "failed" ? -1 : 0),
      )
    : [];
  return (
    <SideDrawer open={open} onClose={onClose} width={640}>
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
              How grading works
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {sample
                ? `One attempt at "${sample.title}"`
                : "One attempt from a train scenario"}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>

        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
          <ToggleButtonGroup
            exclusive
            size="small"
            value={mode}
            onChange={(_, v) => v && setMode(v)}
            sx={{ mb: 2 }}
          >
            {GRADING_SAMPLES.map((s) => (
              <ToggleButton key={s.id} value={s.id} sx={{ px: 1.5 }}>
                {s.label}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>

          {sample ? (
            <Stack spacing={2}>
              <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
                <Line k="Grade">
                  <Box
                    component="span"
                    sx={{ color: GRADE_COLOR[sample.grade], fontWeight: 600 }}
                  >
                    {sample.grade}
                  </Box>
                  <Box component="span" sx={{ color: "text.secondary" }}>
                    {` · ${gradeWhy(sample, bench)}`}
                  </Box>
                </Line>
                <Line k="Reward to your trainer" last>
                  <Box component="span" sx={{ fontWeight: 600 }}>
                    {rewardText}
                  </Box>
                  <Box component="span" sx={{ color: "text.secondary" }}>
                    {sample.reward == null
                      ? " · never sent as 0"
                      : bench
                        ? ` · from ${bench.name}'s grader`
                        : ` · reward ${sample.rewardVersion} · plus each rule's name and result`}
                  </Box>
                </Line>
              </Box>
              <Table size="small" sx={TABLE_SX}>
                <TableHead>
                  <TableRow>
                    <TableCell>{bench ? "Check" : "Pass rule"}</TableCell>
                    <TableCell sx={{ width: 110 }}>Checked by</TableCell>
                    <TableCell sx={{ width: 110 }}>Result</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {rulesInOrder.map((r) => (
                    <TableRow key={r.id}>
                      <TableCell
                        sx={{ ...CELL_SX, color: "text.primary", py: 0.75 }}
                      >
                        {r.text}
                      </TableCell>
                      <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                        {r.by}
                      </TableCell>
                      <TableCell
                        sx={{
                          ...CELL_SX,
                          color: STATE[r.state].color,
                          whiteSpace: "nowrap",
                        }}
                      >
                        {STATE[r.state].label}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Stack>
          ) : (
            <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
              Add a scenario with pass rules to see a sample.
            </Typography>
          )}
        </Box>

        <Box
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {bench
              ? "The grader's expected answers stay on our side."
              : CHECKS_STAY_ON_OUR_SIDE}
          </Typography>
        </Box>
      </Box>
    </SideDrawer>
  );
}
RlGradingDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  env: PropTypes.object,
  envState: PropTypes.object,
};
