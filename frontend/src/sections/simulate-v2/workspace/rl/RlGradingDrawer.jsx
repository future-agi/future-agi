import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  IconButton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import { GRADING_SAMPLES, gradingSampleOf } from "../../_mock/rlGrading";
import { benchGraderOf } from "../../_mock/rlBenchmark";
import { RL_HELP_COPY } from "./rlCopy";

const COPY = RL_HELP_COPY.grading;
const MODE_COPY = { pass: COPY.pass, fail: COPY.fail, unscored: COPY.unscored };

/* Why this grade, in a few words: dev's, or the benchmark's own grader. */
const gradeWhy = (sample, mode, bench) =>
  bench && sample.grade !== "Not scored"
    ? `${bench.name}'s grader ${sample.grade === "Pass" ? "passed" : "failed"} it`
    : MODE_COPY[mode].why;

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
              {COPY.title}
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {COPY.subtitle}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={14} />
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
                <Line k={COPY.grade}>
                  <Box
                    component="span"
                    sx={{ color: GRADE_COLOR[sample.grade], fontWeight: 600 }}
                  >
                    {sample.grade}
                  </Box>
                  <Box component="span" sx={{ color: "text.secondary" }}>
                    {` · ${gradeWhy(sample, mode, bench)}`}
                  </Box>
                </Line>
                <Line k={COPY.reward} last>
                  <Box component="span" sx={{ fontWeight: 600 }}>
                    {rewardText}
                  </Box>
                  <Box component="span" sx={{ color: "text.secondary" }}>
                    {bench && sample.reward != null
                      ? ` · from ${bench.name}'s grader`
                      : ` · ${MODE_COPY[mode].detail(sample.rewardVersion)}`}
                  </Box>
                </Line>
              </Box>
            </Stack>
          ) : (
            <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
              {COPY.notLocked}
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
              : COPY.footer}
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
