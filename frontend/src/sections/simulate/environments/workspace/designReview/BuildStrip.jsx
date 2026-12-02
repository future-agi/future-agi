import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Box, Stack, Typography } from "@mui/material";
import BuildPhaseTable from "../BuildPhaseTable";
import { BUILD_STEP_TOTAL, phaseOfStep, phaseRows } from "../buildSteps";
import {
  BUILD_COPY,
  REVIEW_COPY,
  elapsedWords,
} from "./designReview.constants";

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

function withSources(rows, { agentDone, sources, started, now }) {
  const next = agentDone
    ? rows.map((row, index) =>
        index === 0 ? { ...row, state: "done", note: BUILD_COPY.done } : row,
      )
    : rows;
  if (!sources) return next;
  const note = {
    now: BUILD_COPY.sourcesReading(
      sources.count,
      elapsedWords(now - (Number.isFinite(started) ? started : now)),
    ),
    done: BUILD_COPY.done,
    stopped:
      REVIEW_COPY.sources.failure[sources.code] ||
      REVIEW_COPY.sources.failureFallback,
  }[sources.state];
  return [
    next[0],
    {
      id: "sources",
      label: BUILD_COPY.sourcesLabel,
      range: BUILD_COPY.sourcesRange,
      state: sources.state,
      note,
    },
    ...next.slice(1),
  ];
}

export default function BuildStrip({
  name,
  step,
  stopping = false,
  startedAt,
  readsAgent,
  sources = null,
  sourcesSince = null,
  agentDone = false,
}) {
  const [mounted] = useState(() => Date.now());
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const phase = phaseOfStep(step);
  const started = startedAt ? Date.parse(startedAt) : NaN;
  const sourcesParsed = sourcesSince ? Date.parse(sourcesSince) : NaN;
  const sourcesStarted = Number.isNaN(sourcesParsed)
    ? mounted
    : Math.min(sourcesParsed, now);
  const spinning = agentDone ? sources?.state === "now" : true;
  const line = agentDone
    ? (sources?.state === "now"
        ? BUILD_COPY.sourcesLine
        : BUILD_COPY.sourcesAttentionLine)(name)
    : (stopping ? BUILD_COPY.stoppingLine : BUILD_COPY.line)(
        name,
        phase?.label,
        step?.label,
      );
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
          {spinning && <Spinner />}
          <Typography
            sx={{
              typography: "s2",
              fontWeight: 600,
              flex: 1,
              minWidth: 0,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {line}
            {step && !agentDone && (
              <Box
                component="span"
                sx={{ color: "text.tertiary", fontWeight: 500 }}
              >
                {BUILD_COPY.count(step.no, BUILD_STEP_TOTAL)}
              </Box>
            )}
          </Typography>
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
          >
            {stopping
              ? BUILD_COPY.stoppingAfter
              : agentDone
                ? sources?.state === "now"
                  ? BUILD_COPY.afterNoClock
                  : ""
                : Number.isFinite(started)
                  ? BUILD_COPY.after(elapsedWords(now - started))
                  : BUILD_COPY.afterNoClock}
          </Typography>
        </Stack>
        {step && (
          <BuildPhaseTable
            rows={withSources(phaseRows(step, { stopping, readsAgent }), {
              agentDone,
              sources,
              started: sourcesStarted,
              now,
            })}
          />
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
  }),
  stopping: PropTypes.bool,
  startedAt: PropTypes.string,
  readsAgent: PropTypes.bool,
  sources: PropTypes.shape({
    state: PropTypes.oneOf(["now", "done", "stopped"]).isRequired,
    count: PropTypes.number.isRequired,
    code: PropTypes.string,
  }),
  sourcesSince: PropTypes.string,
  agentDone: PropTypes.bool,
};
