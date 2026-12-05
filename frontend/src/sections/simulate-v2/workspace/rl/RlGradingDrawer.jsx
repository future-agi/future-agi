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
import {
  CHECKS_STAY_ON_OUR_SIDE,
  GRADING_SAMPLES,
  gradingSampleOf,
} from "../../_mock/rlGrading";

const STATE = {
  held: { label: "held", color: "status.success.fg" },
  failed: { label: "failed", color: "status.danger.fg" },
  unchecked: { label: "not checked", color: "text.tertiary" },
};

/* One of the three boxes: a number, a title, then its rows. */
function Stage({ n, title, children }) {
  return (
    <Box
      sx={{
        flex: 1,
        minWidth: 0,
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        display: "flex",
        flexDirection: "column",
      }}
    >
      <Stack
        direction="row"
        spacing={1}
        alignItems="baseline"
        sx={{ px: 1.5, py: 1, borderBottom: 1, borderColor: "divider" }}
      >
        <Typography
          sx={{
            typography: "s3",
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {n}
        </Typography>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {title}
        </Typography>
      </Stack>
      {children}
    </Box>
  );
}
Stage.propTypes = {
  n: PropTypes.number.isRequired,
  title: PropTypes.string.isRequired,
  children: PropTypes.node,
};

const Arrow = () => (
  <Box sx={{ display: "grid", placeItems: "center", flexShrink: 0 }}>
    <Iconify
      icon="solar:alt-arrow-right-linear"
      width={16}
      sx={{ color: "text.tertiary" }}
    />
  </Box>
);

const Row = ({ k, v, color, last }) => (
  <Stack
    direction="row"
    alignItems="baseline"
    justifyContent="space-between"
    spacing={1}
    sx={{
      px: 1.5,
      minHeight: 32,
      py: 0.5,
      borderBottom: last ? 0 : 1,
      borderColor: "divider",
    }}
  >
    <Typography sx={{ typography: "s2", minWidth: 0 }}>{k}</Typography>
    <Typography
      sx={{
        typography: "s2",
        color: color || "text.secondary",
        flexShrink: 0,
        whiteSpace: "nowrap",
      }}
    >
      {v}
    </Typography>
  </Stack>
);
Row.propTypes = {
  k: PropTypes.node,
  v: PropTypes.node,
  color: PropTypes.string,
  last: PropTypes.bool,
};

/*
  How grading works: one sample attempt from a train scenario, left to right:
  each pass rule is checked, the attempt gets a grade, your trainer gets a
  reward and the rule names. Never the reason or the evidence.
*/
export default function RlGradingDrawer({ open, onClose, env, envState }) {
  const [mode, setMode] = useState("pass");
  const sample = gradingSampleOf(env, envState, mode);
  const rewardText = sample?.reward == null ? "none" : String(sample.reward);
  return (
    <SideDrawer open={open} onClose={onClose} width={760}>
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
            <Stack direction="row" spacing={1} alignItems="stretch">
              <Stage n={1} title="Each pass rule is checked">
                {sample.rules.map((r, i) => (
                  <Row
                    key={r.id}
                    k={
                      <>
                        {r.text}
                        <Box
                          component="span"
                          sx={{ color: "text.tertiary", ml: 0.75 }}
                        >
                          {r.by}
                        </Box>
                      </>
                    }
                    v={STATE[r.state].label}
                    color={STATE[r.state].color}
                    last={i === sample.rules.length - 1}
                  />
                ))}
              </Stage>
              <Arrow />
              <Stage n={2} title="The attempt gets a grade">
                <Row
                  k="Grade"
                  v={`${sample.grade}${sample.reward == null ? "" : ` · ${sample.reward}`}`}
                  color={
                    sample.grade === "Pass"
                      ? "status.success.fg"
                      : sample.grade === "Fail"
                        ? "status.danger.fg"
                        : "text.tertiary"
                  }
                  last
                />
              </Stage>
              <Arrow />
              <Stage n={3} title="Your trainer gets">
                <Row k="Reward" v={rewardText} color="text.primary" />
                <Row k="Reward version" v={sample.rewardVersion} />
                {sample.rules.map((r, i) => (
                  <Row
                    key={r.id}
                    k={r.text}
                    v={STATE[r.state].label}
                    color={STATE[r.state].color}
                    last={i === sample.rules.length - 1}
                  />
                ))}
              </Stage>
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
            {CHECKS_STAY_ON_OUR_SIDE}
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
