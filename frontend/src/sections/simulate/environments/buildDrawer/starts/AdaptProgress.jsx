import PropTypes from "prop-types";
import { Alert, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { T12, T13 } from "../drawerStyles";

/*
  How far adapting the environment to the agent has got, while the fit is worked out: the
  step under way, how many are done and how many are left, and on failure the step that failed
  and why. The first step (the agent's version) is the page's own; the rest are the fit's,
  read from the server while it runs (`useHarnessReleaseFit`).
*/

const ICON = {
  done: { icon: "solar:check-circle-linear", color: "status.success.fg" },
  skipped: { icon: "solar:check-circle-linear", color: "text.tertiary" },
  running: { icon: "solar:refresh-circle-linear", color: "text.primary" },
  failed: { icon: "solar:close-circle-linear", color: "status.danger.fg" },
  pending: { icon: "solar:record-circle-linear", color: "text.tertiary" },
};

export default function AdaptProgress({ agentName, steps, onRetry }) {
  const done = steps.filter(
    (s) => s.state === "done" || s.state === "skipped",
  ).length;
  const failed = steps.find((s) => s.state === "failed");
  const current = failed || steps.find((s) => s.state === "running");
  const position = current ? steps.indexOf(current) + 1 : done;
  const left = steps.length - done;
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
      <Stack spacing={0.75}>
        {steps.map((step) => {
          const look = ICON[step.state] || ICON.pending;
          return (
            <Stack
              key={step.key}
              direction="row"
              spacing={1}
              alignItems="flex-start"
              data-state={step.state}
            >
              <Iconify
                icon={look.icon}
                width={16}
                sx={{ color: look.color, flexShrink: 0, mt: "1px" }}
              />
              <Typography
                sx={{
                  ...T12,
                  color:
                    step.state === "running" || step.state === "failed"
                      ? "text.primary"
                      : "text.secondary",
                  fontWeight: step.state === "running" ? 500 : 400,
                }}
              >
                {step.label}
                {step.detail && step.state !== "failed" && (
                  <Typography
                    component="span"
                    sx={{ ...T12, color: "text.tertiary" }}
                  >
                    {` · ${step.detail}`}
                  </Typography>
                )}
              </Typography>
            </Stack>
          );
        })}
      </Stack>
      {failed && (
        <Alert
          severity="error"
          sx={{ ...T12 }}
          action={
            onRetry && (
              <Button size="small" color="inherit" onClick={onRetry}>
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
