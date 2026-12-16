import PropTypes from "prop-types";
import {
  Alert,
  Button,
  LinearProgress,
  Stack,
  Typography,
} from "@mui/material";
import { T12, T13 } from "../drawerStyles";

/*
  How far adapting the environment to the agent has got, while the fit is worked out: a bar of
  the steps done, the step under way with what it found, how many are done and how many are
  left, and on failure the step that failed and why. The first step (the agent's version) is the page's own; the rest are the fit's,
  read from the server while it runs (`useHarnessReleaseFit`).
*/

export default function AdaptProgress({ agentName, steps, onRetry }) {
  const done = steps.filter(
    (s) => s.state === "done" || s.state === "skipped",
  ).length;
  const failed = steps.find((s) => s.state === "failed");
  const current = failed || steps.find((s) => s.state === "running");
  const position = current ? steps.indexOf(current) + 1 : done;
  const left = steps.length - done;
  // A step under way counts for half, so the bar moves when a step starts, not only when it ends.
  const value =
    ((done + (current && !failed ? 0.5 : 0)) / Math.max(steps.length, 1)) * 100;
  return (
    <Stack
      spacing={1}
      role="status"
      aria-live="polite"
      aria-label={`Adapting the environment to ${agentName}`}
      sx={{
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      <Stack direction="row" alignItems="baseline" spacing={1}>
        <Typography sx={{ ...T13, fontWeight: 600, flex: 1 }}>
          {failed
            ? "Adapting to your agent stopped"
            : `Adapting the environment to ${agentName}`}
        </Typography>
        <Typography
          sx={{
            ...T12,
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
            whiteSpace: "nowrap",
          }}
        >
          {`Step ${Math.max(position, 1)} of ${steps.length} · ${done} done, ${left} left`}
        </Typography>
      </Stack>
      <LinearProgress
        variant="determinate"
        value={value}
        color={failed ? "error" : "primary"}
        aria-label={`${done} of ${steps.length} steps done`}
        sx={{ height: 6, borderRadius: 1 }}
      />
      {current && !failed && (
        <Typography
          data-state={current.state}
          sx={{ ...T12, color: "text.primary" }}
        >
          {current.label}
          {current.detail && (
            <Typography
              component="span"
              sx={{ ...T12, color: "text.tertiary" }}
            >
              {` · ${current.detail}`}
            </Typography>
          )}
        </Typography>
      )}
      {failed && (
        <Alert
          severity="error"
          sx={{ ...T12 }}
          action={
            onRetry && (
              <Button variant="outlined" size="small" color="inherit" onClick={onRetry}>
                Retry
              </Button>
            )
          }
        >
          <span>{`${failed.label} failed. `}</span>
          <span>{failed.detail || "Something went wrong."}</span>
        </Alert>
      )}
    </Stack>
  );
}

AdaptProgress.propTypes = {
  agentName: PropTypes.string.isRequired,
  steps: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      state: PropTypes.string.isRequired,
      detail: PropTypes.string,
    }),
  ).isRequired,
  onRetry: PropTypes.func,
};
