import PropTypes from "prop-types";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import BuildPhaseTable from "../BuildPhaseTable";
import { phaseOfStep, phaseRows, stepTotal } from "../buildSteps";
import { waitingCapacityLabel } from "../runs/runs.constants";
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
  capacityQueue = null,
  onOpenLogs,
  heldFor,
}) {
  const waitingForCapacity =
    !stopping && capacityQueue?.state === "waiting_for_capacity";
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (waitingForCapacity) return undefined;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [waitingForCapacity]);
  if (waitingForCapacity) {
    const label = waitingCapacityLabel("waiting_for_capacity", capacityQueue);
    const waitExceeded = capacityQueue?.wait_exceeded === true;
    const tail = waitExceeded
      ? "Waiting longer than expected — still in line, or stop to cancel"
      : capacityQueue?.reason === "org_capacity"
        ? "Starts automatically when a slot frees up"
        : "Starts automatically when a sandbox frees up";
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
              {name ? `${name} · ${label}` : label}
            </Typography>
            <Typography
              sx={{
                typography: "s3",
                color: waitExceeded ? "warning.dark" : "text.tertiary",
                flexShrink: 0,
              }}
            >
              {tail}
            </Typography>
            {onOpenLogs && (
              <Button variant="outlined"
                size="small"
                onClick={onOpenLogs}
                sx={{ color: "text.primary", flexShrink: 0 }}
              >
                Logs
              </Button>
            )}
          </Stack>
        </Box>
      </Box>
    );
  }
  const phase = phaseOfStep(step);
  const started = startedAt ? Date.parse(startedAt) : NaN;
  const held = heldFor !== undefined && !stopping;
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
            {held
              ? BUILD_COPY.heldLine(heldFor)
              : (stopping ? BUILD_COPY.stoppingLine : BUILD_COPY.line)(
                  name,
                  phase?.label,
                  step?.label,
                )}
            {step && !held && (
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
              : held
                ? BUILD_COPY.heldAfter
                : !Number.isFinite(started)
                  ? retry
                    ? BUILD_COPY.retrying(attempt)
                    : BUILD_COPY.afterNoClock
                  : retry
                    ? BUILD_COPY.retryAfter(
                        attempt,
                        elapsedWords(now - started),
                      )
                    : BUILD_COPY.after(elapsedWords(now - started))}
          </Typography>
          {onOpenLogs && (
            <Button variant="outlined"
              size="small"
              onClick={onOpenLogs}
              sx={{ color: "text.primary", flexShrink: 0 }}
            >
              Logs
            </Button>
          )}
        </Stack>
        {brief && <Brief text={BUILD_COPY.brief(brief)} />}
        {step && !held && (
          <BuildPhaseTable rows={phaseRows(step, { stopping, readsAgent })} />
        )}
      </Box>
    </Box>
  );
}

// A brief can run to pages, so it shows two lines until opened.
function Brief({ text }) {
  const ref = useRef(null);
  const [limit, setLimit] = useState(null);
  const [opened, setOpened] = useState(false);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const measure = () => {
      const clamp = parseFloat(getComputedStyle(el).lineHeight) * 2 || 0;
      setLimit(clamp && el.scrollHeight > clamp + 1 ? clamp : null);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [text]);
  return (
    <Box sx={{ px: 2, pb: 1.25 }}>
      <Collapse
        in={!limit || opened}
        collapsedSize={limit ?? 0}
        timeout={reduceMotion ? 0 : "auto"}
      >
        <Typography
          ref={ref}
          sx={{
            typography: "s3",
            color: "text.secondary",
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
          }}
        >
          {text}
        </Typography>
      </Collapse>
      {limit ? (
        <ButtonBase
          aria-expanded={opened}
          onClick={() => setOpened((was) => !was)}
          sx={{ mt: 0.5, gap: 0.25, typography: "s3", color: "text.secondary" }}
        >
          {opened ? BUILD_COPY.briefLess : BUILD_COPY.briefMore}
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={12}
            sx={{
              transform: opened ? "rotate(180deg)" : "none",
              transition: (t) => t.transitions.create("transform"),
              "@media (prefers-reduced-motion: reduce)": { transition: "none" },
            }}
          />
        </ButtonBase>
      ) : null}
    </Box>
  );
}
Brief.propTypes = { text: PropTypes.string.isRequired };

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
  capacityQueue: PropTypes.shape({
    state: PropTypes.string,
    position: PropTypes.number,
    reason: PropTypes.string,
    max_wait_seconds: PropTypes.number,
    wait_exceeded: PropTypes.bool,
  }),
  onOpenLogs: PropTypes.func,
  heldFor: PropTypes.string,
};
