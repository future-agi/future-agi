import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import BuildPhaseTable from "../BuildPhaseTable";
import { phaseOfStep, phaseRows, stepTotal } from "../buildSteps";
import { BUILD_COPY, elapsedWords } from "./designReview.constants";

export function Spinner() {
  return (
    <Box
      sx={{
        width: 10,
        height: 10,
        borderRadius: "50%",
        flexShrink: 0,
        border: "1.5px solid",
        borderColor: "primary.main",
        borderTopColor: "transparent",
        animation: "build-strip-spin 0.7s linear infinite",
        "@keyframes build-strip-spin": { to: { transform: "rotate(360deg)" } },
      }}
    />
  );
}

export default function BuildStrip({
  name,
  step,
  stopping = false,
  startedAt,
  attempt = 1,
  readsAgent,
  brief,
  onOpenLogs,
}) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const phase = phaseOfStep(step);
  const started = startedAt ? Date.parse(startedAt) : NaN;
  const retry = attempt > 1;
  return (
    <Box sx={{ px: 2, pt: 1.5, flexShrink: 0 }}>
      <Box
        role="status"
        aria-live="polite"
        data-testid="build-strip"
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.paper",
          overflow: "hidden",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ px: 2, py: 1.25 }}
        >
          <Spinner />
          <Typography
            sx={{
              typography: "s2",
              fontWeight: 600,
              flex: 1,
              minWidth: 0,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {(stopping ? BUILD_COPY.stoppingLine : BUILD_COPY.line)(
              name,
              phase?.label,
              step?.label,
            )}
            {step && (
              <Box
                component="span"
                sx={{
                  color: "text.tertiary",
                  fontWeight: 500,
                  whiteSpace: "nowrap",
                }}
              >
                {BUILD_COPY.count(step.no, stepTotal(step))}
              </Box>
            )}
          </Typography>
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
          >
            {stopping
              ? BUILD_COPY.stoppingAfter
              : !Number.isFinite(started)
                ? retry
                  ? BUILD_COPY.retrying(attempt)
                  : BUILD_COPY.afterNoClock
                : retry
                  ? BUILD_COPY.retryAfter(attempt, elapsedWords(now - started))
                  : BUILD_COPY.after(elapsedWords(now - started))}
          </Typography>
          {onOpenLogs && (
            <Button
              size="small"
              onClick={onOpenLogs}
              sx={{ color: "text.primary", flexShrink: 0 }}
            >
              Logs
            </Button>
          )}
        </Stack>
        {brief && (
          <Typography
            sx={{
              typography: "s3",
              color: "text.secondary",
              px: 2,
              pb: 1.25,
              whiteSpace: "pre-wrap",
            }}
          >
            {BUILD_COPY.brief(brief)}
          </Typography>
        )}
        {step && (
          <BuildPhaseTable rows={phaseRows(step, { stopping, readsAgent })} />
        )}
      </Box>
    </Box>
  );
}

BuildStrip.propTypes = {
  name: PropTypes.string,
  step: PropTypes.shape({
    no: PropTypes.number.isRequired,
    phase: PropTypes.string,
    label: PropTypes.string.isRequired,
    design: PropTypes.bool,
  }),
  stopping: PropTypes.bool,
  startedAt: PropTypes.string,
  // The job's attempt; a retry, automatic or Run it again, is attempt 2 and up.
  attempt: PropTypes.number,
  readsAgent: PropTypes.bool,
  // What was asked for, when the build is a design from scratch.
  brief: PropTypes.string,
  onOpenLogs: PropTypes.func,
};
