import PropTypes from "prop-types";
import { Box, Tooltip } from "@mui/material";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { RL_RUNS_COPY, pct, rlCapSx } from "./rl.constants";

const COPY = RL_RUNS_COPY.heldOut;

const Muted = ({ children, title = "" }) => (
  <Tooltip arrow title={title}>
    <Box component="span" sx={{ color: "text.tertiary" }}>
      {children}
    </Box>
  </Tooltip>
);
Muted.propTypes = { children: PropTypes.node, title: PropTypes.string };

// The runs read says only that a test is running, so the cell says Testing, no progress.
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

// A run's latest held-out test as the runs read sends it: the score, Testing while it
// runs, too few graded, or Not scored. Held-out starts from the trainer, not from here.
export default function RlHeldOutCell({ run }) {
  const { heldOut } = run;
  // Untagged attempts never get a held-out test: nothing to explain.
  if (run.kind === "untagged") return <Muted>—</Muted>;
  if (!heldOut) {
    if (run.state === "running")
      return <Muted title={COPY.stillTraining}>—</Muted>;
    if (run.state === "cancelled")
      return <Muted title={COPY.cancelled}>—</Muted>;
    return <Muted title={COPY.noneLinked}>—</Muted>;
  }
  if (heldOut.state === "running") return <Testing />;
  if (heldOut.passRate == null) {
    // The longest value: capped while the runs frame is narrow (beside the chat), so the
    // column doesn't push Status past it; the RL training page has no such frame and keeps the cap.
    if (heldOut.coverageTooLow) {
      return (
        <OverflowTooltip title={COPY.coverageTooLow}>
          <Box
            component="span"
            sx={{ ...rlCapSx(100), color: "text.tertiary" }}
          >
            {COPY.coverageTooLow}
          </Box>
        </OverflowTooltip>
      );
    }
    return (
      <Muted title={heldOut.state === "failed" ? COPY.failed : ""}>
        {COPY.notScored}
      </Muted>
    );
  }
  return (
    <Tooltip arrow title={heldOut.ci95 ? COPY.range(heldOut.ci95) : ""}>
      <Box component="span" sx={{ color: "text.primary" }}>
        {pct(heldOut.passRate)}
      </Box>
    </Tooltip>
  );
}

RlHeldOutCell.propTypes = {
  run: PropTypes.shape({
    kind: PropTypes.string,
    state: PropTypes.string,
    heldOut: PropTypes.shape({
      evaluationId: PropTypes.string,
      state: PropTypes.string,
      passRate: PropTypes.number,
      ci95: PropTypes.arrayOf(PropTypes.number),
      coverageTooLow: PropTypes.bool,
    }),
  }).isRequired,
};
