import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  IconButton,
  MenuItem,
  Select,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import { alpha, keyframes, useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { statusColors } from "src/utils/runStatus";
import {
  LOG_KEPT_DAYS,
  firstErrorOf,
  formatClock,
  formatSpan,
  logText,
  shareOf,
  stepEndedOnWarning,
  summaryOf,
  triggerTextDownload,
} from "./sandboxLogUtils";
import useLogClock from "./useLogClock";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

const UNAVAILABLE_REASON_COPY = {
  not_started: "This sandbox hasn't started yet.",
  no_sandbox_job: "This run did not use a sandbox.",
  no_sandbox_logs: "This run did not use a sandbox.",
  no_trial_logs: "No sandbox logs were recorded for this trial.",
  diagnostics_unavailable: "Sandbox logs aren't available yet.",
  expired: "Sandbox logs have expired.",
  deleted: "This sandbox is no longer available.",
};

function unavailableMessage(reason) {
  if (!reason || typeof reason !== "string") return null;
  const trimmed = reason.trim();
  if (!trimmed) return null;
  if (UNAVAILABLE_REASON_COPY[trimmed]) {
    return UNAVAILABLE_REASON_COPY[trimmed];
  }
  if (/^[a-z0-9_]+$/.test(trimmed)) return null;
  return trimmed;
}

const SOURCES = [
  { id: "all", label: "All" },
  { id: "agent", label: "Your agent" },
  { id: "system", label: "System" },
  { id: "world", label: "World" },
];

const LEVELS = [
  { id: "all", label: "All levels" },
  { id: "warn", label: "Warnings and errors" },
  { id: "error", label: "Errors only" },
];

/* Matches the 32px selects beside it; neutral outline per the design system. */
const ICON_BTN_SX = {
  width: 32,
  height: 32,
  flexShrink: 0,
  borderRadius: 0.75,
  border: "1px solid",
  borderColor: "divider",
  color: "text.secondary",
};

const LEVEL_RANK = { debug: 0, info: 1, warn: 2, error: 3 };
const SOURCE_WORD = { agent: "agent", system: "system", world: "world" };

const pulse = keyframes`
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
`;

function StatusDot({ role, size = 8, live = false }) {
  const theme = useTheme();
  const colors = statusColors(theme, role);
  return (
    <Box
      component="span"
      sx={{
        display: "inline-block",
        width: size,
        height: size,
        borderRadius: "50%",
        flexShrink: 0,
        bgcolor: colors.solid,
        animation: live ? `${pulse} 1.6s ease-in-out infinite` : "none",
        "@media (prefers-reduced-motion: reduce)": { animation: "none" },
      }}
    />
  );
}
StatusDot.propTypes = {
  role: PropTypes.string.isRequired,
  size: PropTypes.number,
  live: PropTypes.bool,
};

function CopySandboxIdButton({ id }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef(null);

  useEffect(
    () => () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    },
    [],
  );

  const handleCopy = async () => {
    await copyToClipboard(id);
    setCopied(true);
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => setCopied(false), 1500);
  };

  return (
    <Tooltip arrow title={copied ? "Copied" : "Copy sandbox ID"}>
      <IconButton
        size="small"
        aria-label="Copy sandbox ID"
        onClick={handleCopy}
        sx={{
          border: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Iconify
          icon={copied ? "solar:check-circle-linear" : "solar:copy-linear"}
          width={14}
        />
      </IconButton>
    </Tooltip>
  );
}
CopySandboxIdButton.propTypes = {
  id: PropTypes.string.isRequired,
};

function StepIcon({ status, endedOnWarning }) {
  if (status === "running") {
    return <StatusDot role="info" size={8} live />;
  }
  if (status === "pending") {
    return (
      <Box
        data-step-icon="pending"
        sx={{
          width: 12,
          height: 12,
          borderRadius: "50%",
          border: "1.5px solid",
          borderColor: "divider",
        }}
      />
    );
  }
  if (status === "failed") {
    return (
      <Iconify
        data-step-icon="failed"
        icon="solar:close-circle-bold"
        width={14}
        sx={{ color: "status.danger.fg" }}
      />
    );
  }
  if (status === "warning" || endedOnWarning) {
    return (
      <Iconify
        data-step-icon="warning"
        icon="solar:danger-triangle-bold"
        width={14}
        sx={{ color: "status.warning.fg" }}
      />
    );
  }
  return (
    <Iconify
      data-step-icon="done"
      icon="solar:check-circle-bold"
      width={14}
      sx={{ color: "status.success.fg" }}
    />
  );
}
StepIcon.propTypes = {
  status: PropTypes.string,
  endedOnWarning: PropTypes.bool,
};

// One step's row; the loading rows share it so nothing shifts when the log lands.
const STEP_ROW_SX = {
  width: "100%",
  display: "grid",
  gridTemplateColumns:
    "12px 14px minmax(140px, 200px) minmax(0, 1fr) auto 56px",
  alignItems: "center",
  columnGap: 1.25,
  px: 1.5,
  height: 36,
};

const Bar = ({ width, height = 12 }) => (
  <Skeleton
    variant="rounded"
    width={width}
    height={height}
    // A fixed width is a design width, not a minimum: it shrinks in a narrow drawer.
    sx={{ bgcolor: "divider", maxWidth: "100%" }}
  />
);
Bar.propTypes = {
  width: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  height: PropTypes.number,
};

function SandboxLineSkeleton({ minHeight }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ minHeight }}
    >
      <Stack direction="row" alignItems="center" spacing={0.75}>
        <Skeleton
          variant="circular"
          width={8}
          height={8}
          sx={{ bgcolor: "divider" }}
        />
        <Bar width={56} height={14} />
      </Stack>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Bar width={360} />
      </Box>
      <Stack direction="row" alignItems="center" spacing={0.5}>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          Sandbox
        </Typography>
        <Bar width={96} />
      </Stack>
    </Stack>
  );
}

const SKELETON_ROWS = [
  [120, "40%"],
  [140, "55%"],
  [110, "35%"],
  [90, "50%"],
  [130, "30%"],
  [80, "45%"],
];

function StepRowsSkeleton() {
  return SKELETON_ROWS.map(([label, summary], i) => (
    <Box
      key={label}
      sx={{
        ...STEP_ROW_SX,
        // A loaded row's border sits outside its 36px.
        height: i ? 37 : 36,
        borderTop: i ? "1px solid" : "none",
        borderColor: "divider",
      }}
    >
      <Box />
      <Skeleton
        variant="circular"
        width={14}
        height={14}
        sx={{ bgcolor: "divider" }}
      />
      <Bar width={label} height={14} />
      <Bar width={summary} />
      <Box />
      <Box sx={{ display: "flex", justifyContent: "flex-end" }}>
        <Bar width={28} />
      </Box>
    </Box>
  ));
}

SandboxLineSkeleton.propTypes = { minHeight: PropTypes.number };

/* The sandbox in one line, outcome first: how it ended, how long, when, how
   big, when it was removed; its ID to copy at the end. */
// A step's lines while they load: time, level, then the message.
function StepLinesSkeleton() {
  return ["70%", "45%", "60%"].map((message) => (
    <Box
      key={message}
      data-testid="step-lines-loading"
      sx={{
        display: "grid",
        gridTemplateColumns: "64px 52px minmax(0, 1fr)",
        columnGap: 1.25,
        alignItems: "center",
        px: 1.5,
        height: 20,
      }}
    >
      <Bar width={52} />
      <Bar width={32} />
      <Bar width={message} />
    </Box>
  ));
}

function SandboxLine({
  sandbox: sb,
  live,
  outcome: logOutcome,
  duration,
  minHeight,
}) {
  const failed = !live && sb.exitCode != null && sb.exitCode !== 0;
  const stopped = !live && sb.exitCode == null && logOutcome === "stopped";
  const outcomeLabel = live
    ? "Running"
    : sb.exitCode == null
      ? stopped
        ? "Stopped"
        : "Ended"
      : failed
        ? `Exit ${sb.exitCode}`
        : `Exited ${sb.exitCode}`;

  const dotRole = live
    ? "info"
    : failed
      ? "danger"
      : stopped
        ? "neutral"
        : sb.exitCode === 0
          ? "success"
          : "neutral";

  const resources = [
    sb.cpu != null ? `${sb.cpu} CPU` : null,
    sb.memoryGb != null ? `${sb.memoryGb} GB` : null,
  ]
    .filter(Boolean)
    .join(" · ");

  const timeRange =
    sb.startedAt != null && sb.endedAt != null
      ? `${formatClock(sb.startedAt)} → ${formatClock(sb.endedAt)}`
      : sb.startedAt != null && live
        ? `${formatClock(sb.startedAt)} → now`
        : sb.startedAt != null
          ? formatClock(sb.startedAt)
          : null;

  const facts = [
    duration != null ? formatSpan(duration) : null,
    timeRange,
    resources || null,
    sb.cleanedAt != null
      ? `cleaned up ${formatClock(sb.cleanedAt)}`
      : live
        ? "cleaned up when it ends"
        : null,
  ].filter(Boolean);

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      flexWrap="wrap"
      useFlexGap
      sx={{ minWidth: 0, minHeight }}
    >
      <Stack direction="row" alignItems="center" spacing={0.75}>
        <StatusDot role={dotRole} size={8} live={live} />
        <Typography
          sx={{
            typography: "s1",
            fontWeight: 600,
            color: failed ? "status.danger.fg" : "text.primary",
          }}
        >
          {outcomeLabel}
        </Typography>
      </Stack>
      <Typography
        sx={{ typography: "s2", color: "text.secondary", flex: 1, minWidth: 0 }}
      >
        {facts.join("  ·  ")}
      </Typography>
      {Boolean(sb.id) && (
        <Stack direction="row" alignItems="center" spacing={0.5}>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            Sandbox
          </Typography>
          <Box
            component="span"
            sx={{
              fontFamily: MONO,
              fontSize: 12,
              color: "text.secondary",
              pl: 0.25,
            }}
          >
            {sb.id}
          </Box>
          <CopySandboxIdButton id={sb.id} />
        </Stack>
      )}
    </Stack>
  );
}
SandboxLine.propTypes = {
  sandbox: PropTypes.object.isRequired,
  live: PropTypes.bool,
  outcome: PropTypes.string,
  duration: PropTypes.number,
  minHeight: PropTypes.number,
};

function LogLine({ line, at, highlight, lineRef }) {
  const tone =
    line.level === "error"
      ? "status.danger.fg"
      : line.level === "warn"
        ? "status.warning.fg"
        : line.level === "debug"
          ? "text.disabled"
          : "text.primary";

  return (
    <Box
      ref={lineRef}
      data-line-id={line.id}
      data-highlighted={highlight ? "true" : undefined}
      sx={{
        display: "grid",
        gridTemplateColumns: "64px 52px minmax(0, 1fr)",
        columnGap: 1.25,
        px: 1.5,
        py: "1px",
        fontFamily: MONO,
        fontSize: 12,
        lineHeight: "18px",
        bgcolor: highlight
          ? "action.selected"
          : line.level === "error"
            ? (theme) =>
                alpha(
                  theme.palette.error.main,
                  theme.palette.mode === "dark" ? 0.08 : 0.06,
                )
            : "transparent",
        "&:hover": { bgcolor: "action.hover" },
      }}
    >
      <Box component="span" sx={{ color: "text.disabled" }}>
        {at != null ? formatClock(at) : "--:--:--"}
      </Box>
      <Box component="span" sx={{ color: "text.tertiary" }}>
        {SOURCE_WORD[line.source] || line.source}
      </Box>
      <Box
        component="span"
        sx={{ color: tone, whiteSpace: "pre-wrap", wordBreak: "break-word" }}
      >
        {line.world && (
          <Box component="span" sx={{ color: "text.disabled", mr: 1 }}>
            {line.world}
          </Box>
        )}
        {line.text}
      </Box>
    </Box>
  );
}
LogLine.propTypes = {
  line: PropTypes.object.isRequired,
  at: PropTypes.number,
  highlight: PropTypes.bool,
  lineRef: PropTypes.func,
};

/**
 * One sandbox's log: its facts, then its steps with their lines. Failed steps
 * open on their own; a search opens every step it matches in. Live logs stay
 * pinned to the running step and follow the newest line.
 *
 * `focusLineId` scrolls to and highlights one line (e.g. a trial turn's error).
 * `hideFacts` drops the sandbox facts strip where the page above already shows them.
 * `compact` fits the toolbar on one row in a narrow pane: selects for filters
 * and icon buttons for First error and Download.
 * `fill` sits it in a page column: blocks 16px apart, and the step list takes
 * the height left below them and scrolls inside it.
 */
export default function LogViewer({
  log,
  focusLineId = null,
  hideFacts = false,
  compact = false,
  maxHeight = null,
  fill = false,
  emptyText = null,
  loading = false,
  error = null,
  onDownload = null,
  onLoadMore = null,
  loadingMore = false,
  onRetry = null,
  retrying = false,
}) {
  const [query, setQuery] = useState("");
  const [level, setLevel] = useState("all");
  const [source, setSource] = useState("all");
  const [open, setOpen] = useState(() => new Set());
  // Steps the reader opened before their lines had loaded.
  const [wanted, setWanted] = useState(() => new Set());
  const [askedCursor, setAskedCursor] = useState(null);
  const [lit, setLit] = useState(focusLineId);
  const [downloadError, setDownloadError] = useState(null);
  // `retrying` is also true on a background poll; Try again spins only for its
  // own click, until that load ends.
  const [retryClicked, setRetryClicked] = useState(false);
  const wasRetrying = useRef(retrying);
  useEffect(() => {
    if (wasRetrying.current && !retrying) setRetryClicked(false);
    wasRetrying.current = retrying;
  }, [retrying]);
  const lineRefs = useRef({});
  const boxRef = useRef(null);
  const now = useLogClock(Boolean(log?.live), 1000);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  // Loading draws the loaded layout, with bars where the values go.
  const skeleton = loading && !log;
  const rowHeight = fill ? 32 : undefined;

  const startedAt = log?.sandbox?.startedAt ?? null;
  const q = query.trim().toLowerCase();
  const filtering = Boolean(q) || level !== "all" || source !== "all";
  const rawSteps = useMemo(() => log?.steps || [], [log?.steps]);
  const showSource = rawSteps.some((s) =>
    (s.lines || []).some((l) => l.source === "agent"),
  );

  const steps = useMemo(
    () =>
      rawSteps.map((s) => {
        const rawLines = s.lines || [];
        const shown = rawLines.filter(
          (l) =>
            (level === "all" ||
              (LEVEL_RANK[l.level] ?? LEVEL_RANK.info) >= LEVEL_RANK[level]) &&
            (source === "all" || l.source === source) &&
            (!q || (l.text || "").toLowerCase().includes(q)),
        );
        const countedLines = filtering ? shown : rawLines;
        const computedErrors = countedLines.filter(
          (l, i) =>
            l.level === "error" && countedLines[i - 1]?.level !== "error",
        ).length;
        const computedWarns = countedLines.filter(
          (l) => l.level === "warn",
        ).length;
        return {
          ...s,
          lines: rawLines,
          shown,
          /* One error per run of error lines: a traceback is one error. Prefer
             backend counts when unfiltered so truncated logs never under-count. */
          errors:
            !filtering && s.errorCount != null ? s.errorCount : computedErrors,
          warns:
            !filtering && s.warningCount != null
              ? s.warningCount
              : computedWarns,
          endedOnWarning: stepEndedOnWarning(s),
          summary: summaryOf(s),
        };
      }),
    [rawSteps, level, source, q, filtering],
  );

  const totalMs = useMemo(() => {
    const maxEnd = Math.max(
      0,
      ...rawSteps
        .filter((s) => s.ms != null)
        .map((s) => (s.startMs || 0) + s.ms),
    );
    const sumMs = rawSteps.reduce(
      (acc, s) => acc + (s.ms != null ? s.ms : 0),
      0,
    );
    return maxEnd || sumMs;
  }, [rawSteps]);

  /* The slowest finished step reads first: its time is bold. Only when one
     step stands out; a tie bolds nothing. */
  const finished = rawSteps.filter(
    (s) =>
      (s.status === "done" ||
        s.status === "warning" ||
        s.status === "failed") &&
      s.ms != null,
  );
  const effectiveTotalMs = (!filtering && log?.totalDurationMs) || totalMs;
  /* The slowest step and its share say something only with steps to compare
     and known durations. */
  const showShare =
    rawSteps.length > 2 && finished.length > 0 && effectiveTotalMs > 0;
  const maxMs = Math.max(0, ...finished.map((s) => s.ms || 0));
  const atMax = finished.filter((s) => formatSpan(s.ms) === formatSpan(maxMs));
  const computedSlowestId = atMax.length === 1 ? atMax[0].id : null;
  const slowestId =
    !filtering && log?.slowestStepId ? log.slowestStepId : computedSlowestId;

  const firstError = useMemo(() => firstErrorOf(log), [log]);

  const logKey = `${log?.kind ?? ""}|${log?.title ?? ""}|${log?.sandbox?.id ?? ""}`;
  const prevLogKeyRef = useRef(logKey);
  const failedStepIds = useMemo(
    () =>
      rawSteps
        .filter((s) => s.status === "failed")
        .map((s) => s.id)
        .join(","),
    [rawSteps],
  );
  const focusStepId = useMemo(
    () =>
      focusLineId
        ? rawSteps.find((s) =>
            (s.lines || []).some((l) => l.id === focusLineId),
          )?.id ?? null
        : null,
    [rawSteps, focusLineId],
  );
  const singleStepId = rawSteps.length === 1 ? rawSteps[0].id : null;

  /* Open failed, focused, or single steps when the log arrives or a live step fails. */
  useEffect(() => {
    const switched = prevLogKeyRef.current !== logKey;
    prevLogKeyRef.current = logKey;
    if (switched) {
      setDownloadError(null);
      setWanted(new Set());
      setAskedCursor(null);
    }
    setOpen((prev) => {
      const next = switched ? new Set() : new Set(prev);
      if (failedStepIds) {
        failedStepIds.split(",").forEach((id) => {
          if (id) next.add(id);
        });
      }
      if (focusStepId) next.add(focusStepId);
      if (!next.size && singleStepId) next.add(singleStepId);
      return next;
    });
    setLit(focusLineId);
  }, [logKey, focusLineId, failedStepIds, focusStepId, singleStepId]);

  useEffect(() => {
    if (lit && lineRefs.current[lit]) {
      lineRefs.current[lit].scrollIntoView?.({ block: "center" });
    }
  }, [lit, open]);

  /* A live log keeps its running step open as execution moves on. */
  const runningId = rawSteps.find((s) => s.status === "running")?.id;

  /* A filter opens the steps it matches in once, when it changes; after that
     the step's own toggle decides. */
  const filterKey = filtering ? `${q}|${level}|${source}` : "";
  const listed = filtering ? steps.filter((s) => s.shown.length > 0) : steps;
  const matchedIds = filtering ? listed.map((s) => s.id).join(",") : "";
  const seededFilterRef = useRef("");
  useEffect(() => {
    if (seededFilterRef.current === filterKey) return;
    seededFilterRef.current = filterKey;
    if (!filterKey) return;
    setOpen((prev) => {
      const next = new Set(prev);
      matchedIds.split(",").forEach((id) => id && next.add(id));
      return next;
    });
  }, [filterKey, matchedIds]);

  /* A live log follows its newest line. */
  const lineCount = rawSteps.reduce((n, s) => n + (s.lines?.length || 0), 0);
  useEffect(() => {
    const box = boxRef.current;
    if (log?.live && !filtering && !lit && box) {
      box.scrollTop = box.scrollHeight;
    }
  }, [lineCount, log?.live, filtering, lit]);

  /* An opened step with no lines yet pages on until it has some or the log runs out.
     Each page is asked for once, so a failed page waits for Load more. */
  const cursor = log?.nextCursor ?? null;
  const awaitingLines = rawSteps.some(
    (s) => wanted.has(s.id) && open.has(s.id) && !s.lines?.length,
  );
  useEffect(() => {
    if (!awaitingLines || cursor == null || !onLoadMore || loadingMore) return;
    if (askedCursor === cursor) return;
    setAskedCursor(cursor);
    onLoadMore();
  }, [awaitingLines, cursor, onLoadMore, loadingMore, askedCursor]);
  const loadLines = (id) => {
    want(id);
    setAskedCursor(cursor);
    onLoadMore();
  };

  // A 404 means there is no log to load: say so, with nothing to retry.
  const loadFailed = Boolean(error) && error?.statusCode !== 404;
  if (!skeleton && loadFailed && !log) {
    return (
      // Where the log would be, like the environments list's error.
      <Stack
        role="alert"
        spacing={0.5}
        alignItems="center"
        justifyContent="center"
        sx={{ py: 8, textAlign: "center", ...(fill && { flex: 1 }) }}
      >
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          Couldn&apos;t load the sandbox logs.
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          Something went wrong.
        </Typography>
        {onRetry && (
          <Box sx={{ pt: 1 }}>
            <LoadingButton
              variant="outlined"
              size="small"
              loading={retryClicked && retrying}
              onClick={() => {
                setRetryClicked(true);
                onRetry();
              }}
            >
              Try again
            </LoadingButton>
          </Box>
        )}
      </Stack>
    );
  }

  if (
    !skeleton &&
    (!log ||
      log.available === false ||
      ((log.steps?.length || 0) === 0 && !log.live))
  ) {
    const unavailableText =
      unavailableMessage(log?.unavailableReason) ||
      emptyText ||
      "No log for this yet.";
    return (
      // Centred where the log would be, like the load error above.
      <Stack
        alignItems="center"
        justifyContent="center"
        sx={{ py: 8, textAlign: "center", ...(fill && { flex: 1 }) }}
      >
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {unavailableText}
        </Typography>
      </Stack>
    );
  }

  const want = (id) => setWanted((prev) => new Set(prev).add(id));
  const toggle = (id) => {
    // A step whose lines are on a later page fetches them once the reader opens it.
    if (!open.has(id) && !rawSteps.find((s) => s.id === id)?.lines?.length)
      want(id);
    setOpen((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const jumpToError = () => {
    if (!firstError) return;
    setQuery("");
    setLevel("all");
    setSource("all");
    setOpen((prev) => new Set(prev).add(firstError.step.id));
    setLit(firstError.line.id);
  };

  const handleDownload = async () => {
    setDownloadError(null);
    try {
      if (onDownload) {
        await onDownload(log);
        return;
      }
      const sbId = log.sandbox?.id || "sandbox";
      const kind = log.kind || "sandbox";
      triggerTextDownload(logText(log), `${sbId}-${kind}.log`);
    } catch {
      setDownloadError("Could not download the log. Try again.");
    }
  };

  const levelSelect = (
    <Select
      size="small"
      value={level}
      onChange={(e) => setLevel(e.target.value)}
      disabled={skeleton}
      inputProps={{ "aria-label": "Log level filter" }}
      sx={{ typography: "s2", height: 32, flexShrink: 0 }}
    >
      {LEVELS.map((l) => (
        <MenuItem key={l.id} value={l.id}>
          {l.label}
        </MenuItem>
      ))}
    </Select>
  );

  const sb = log?.sandbox;
  const keptDays = sb?.keptDays || LOG_KEPT_DAYS;
  const duration =
    log?.live && sb?.startedAt != null
      ? Math.max(0, now - sb.startedAt)
      : sb?.startedAt != null && sb?.endedAt != null
        ? Math.max(0, sb.endedAt - sb.startedAt)
        : log?.totalDurationMs ??
          (typeof log?.span === "number" ? log.span : null);

  return (
    <Stack
      spacing={fill ? 2 : 1.5}
      aria-busy={skeleton}
      data-testid={skeleton ? "log-viewer-loading" : undefined}
      sx={{ minWidth: 0, ...(fill && { flex: 1, minHeight: 0 }) }}
    >
      {/* On a page every block is as tall as the toolbar, so the 16px gaps read evenly. */}
      {!hideFacts && skeleton && <SandboxLineSkeleton minHeight={rowHeight} />}
      {!hideFacts && sb && (
        <SandboxLine
          sandbox={sb}
          live={Boolean(log?.live)}
          outcome={log.outcome}
          duration={duration}
          minHeight={rowHeight}
        />
      )}

      {compact ? (
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <FormSearchField
            searchQuery={query}
            onChange={(e) => setQuery(e.target.value)}
            size="small"
            disabled={skeleton}
            placeholder="Search the log"
            sx={{ flex: 1, minWidth: 0 }}
          />
          {levelSelect}
          {showSource && (
            <Select
              size="small"
              value={source}
              onChange={(e) => setSource(e.target.value)}
              inputProps={{ "aria-label": "Log source filter" }}
              sx={{ typography: "s2", height: 32, flexShrink: 0 }}
            >
              {SOURCES.map((s) => (
                <MenuItem key={s.id} value={s.id}>
                  {s.id === "all" ? "All sources" : s.label}
                </MenuItem>
              ))}
            </Select>
          )}
          {log?.live && hideFacts && (
            <Tooltip title="Live">
              <Box sx={{ display: "flex", alignItems: "center" }}>
                <StatusDot role="info" size={7} live />
              </Box>
            </Tooltip>
          )}
          <Tooltip title={firstError ? "First error" : "No errors"}>
            <span>
              <IconButton
                size="small"
                disabled={!firstError}
                onClick={jumpToError}
                aria-label="First error"
                sx={ICON_BTN_SX}
              >
                <Iconify icon="solar:danger-circle-linear" width={16} />
              </IconButton>
            </span>
          </Tooltip>
          <Tooltip
            title={`Download (up to 4 MiB / 50k lines) · kept ${keptDays} days · secrets are hidden`}
          >
            <IconButton
              size="small"
              disabled={skeleton}
              onClick={handleDownload}
              aria-label="Download"
              sx={ICON_BTN_SX}
            >
              <Iconify icon="solar:download-minimalistic-linear" width={16} />
            </IconButton>
          </Tooltip>
        </Stack>
      ) : (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          flexWrap="wrap"
          useFlexGap
        >
          <FormSearchField
            searchQuery={query}
            onChange={(e) => setQuery(e.target.value)}
            size="small"
            disabled={skeleton}
            placeholder="Search the log"
            sx={{ width: 220 }}
          />
          {levelSelect}
          {showSource && (
            <ToggleButtonGroup
              size="small"
              exclusive
              aria-label="Log source filter"
              value={source}
              onChange={(_, v) => v && setSource(v)}
            >
              {SOURCES.map((s) => (
                <ToggleButton key={s.id} value={s.id} sx={{ typography: "s2" }}>
                  {s.label}
                </ToggleButton>
              ))}
            </ToggleButtonGroup>
          )}
          <Box flex={1} />
          {log?.live && hideFacts && (
            <Stack direction="row" alignItems="center" spacing={0.75}>
              <StatusDot role="info" size={7} live />
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                Live
              </Typography>
            </Stack>
          )}
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!firstError}
            onClick={jumpToError}
            startIcon={<Iconify icon="solar:danger-circle-linear" width={14} />}
          >
            First error
          </Button>
          <Tooltip
            describeChild
            title={`Kept ${keptDays} days · up to 4 MiB / 50k lines · secrets are hidden`}
          >
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={skeleton}
              onClick={handleDownload}
              startIcon={
                <Iconify icon="solar:download-minimalistic-linear" width={14} />
              }
            >
              Download
            </Button>
          </Tooltip>
        </Stack>
      )}

      {downloadError && (
        <Stack role="alert" direction="row" alignItems="center" spacing={1}>
          <Typography
            sx={{
              typography: "s3",
              color: "status.danger.fg",
              flex: 1,
              minWidth: 0,
            }}
          >
            {downloadError}
          </Typography>
          <IconButton
            size="small"
            aria-label="Dismiss download error"
            onClick={() => setDownloadError(null)}
            sx={{ color: "status.danger.fg" }}
          >
            <Iconify icon="mingcute:close-line" width={14} />
          </IconButton>
        </Stack>
      )}

      {error && log && (
        <Typography
          role="status"
          sx={{ typography: "s3", color: "status.warning.fg" }}
        >
          Could not refresh — retrying.
        </Typography>
      )}

      {log?.truncated && (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {log.returnedEntries != null && log.totalEntries != null
            ? `Showing ${log.returnedEntries} of ${log.totalEntries} lines. Load more or download (up to 4 MiB / 50k lines).`
            : "Showing the first page of lines. Load more or download (up to 4 MiB / 50k lines)."}
        </Typography>
      )}

      <Box
        ref={boxRef}
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          overflow: "auto",
          // Takes its content's height, and no more than what the page has left.
          ...(fill
            ? { flex: "0 1 auto", minHeight: 0 }
            : maxHeight && { maxHeight }),
        }}
      >
        {skeleton && <StepRowsSkeleton />}
        {listed.map((s, i) => {
          const isOpen = open.has(s.id) || s.id === runningId;

          const isFinished =
            s.status === "done" ||
            s.status === "warning" ||
            s.status === "failed";
          const summaryColor =
            s.errors > 0
              ? "status.danger.fg"
              : s.endedOnWarning
                ? "status.warning.fg"
                : "text.tertiary";

          return (
            <Box
              key={s.id}
              sx={{
                borderTop: i ? "1px solid" : "none",
                borderColor: "divider",
              }}
            >
              <ButtonBase
                onClick={() => toggle(s.id)}
                disabled={s.status === "pending"}
                aria-expanded={isOpen}
                sx={{
                  ...STEP_ROW_SX,
                  textAlign: "left",
                  "&:hover": { bgcolor: "action.hover" },
                }}
              >
                <Iconify
                  icon="solar:alt-arrow-right-linear"
                  width={12}
                  sx={{
                    color: "text.disabled",
                    transform: isOpen ? "rotate(90deg)" : "none",
                    transition: "transform 120ms",
                    visibility: s.status === "pending" ? "hidden" : "visible",
                  }}
                />
                <Box
                  data-step-icon={
                    s.status === "running"
                      ? "running"
                      : s.status === "pending"
                        ? "pending"
                        : s.status === "failed"
                          ? "failed"
                          : s.status === "warning" || s.endedOnWarning
                            ? "warning"
                            : "done"
                  }
                  sx={{ width: 14, display: "grid", placeItems: "center" }}
                >
                  <StepIcon
                    status={s.status}
                    endedOnWarning={s.endedOnWarning}
                  />
                </Box>
                <Typography
                  noWrap
                  sx={{
                    typography: "s1",
                    fontWeight: 500,
                    color:
                      s.status === "pending" ? "text.disabled" : "text.primary",
                  }}
                >
                  {s.label}
                </Typography>
                {/* What the step came to, so the log reads without opening it. */}
                <Typography
                  noWrap
                  title={s.summary || undefined}
                  sx={{
                    fontFamily: MONO,
                    fontSize: 12,
                    color: summaryColor,
                    visibility: isOpen ? "hidden" : "visible",
                  }}
                >
                  {s.summary}
                </Typography>
                <Stack direction="row" spacing={1.25} justifyContent="flex-end">
                  {s.errors > 0 && (
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "status.danger.fg",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {s.errors} error{s.errors === 1 ? "" : "s"}
                    </Typography>
                  )}
                  {s.warns > 0 && (
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "status.warning.fg",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {s.warns} warning{s.warns === 1 ? "" : "s"}
                    </Typography>
                  )}
                </Stack>
                {/* Slowest step in bold; hover gives its share of the sandbox's whole time. */}
                <Tooltip
                  title={
                    showShare && isFinished && s.ms != null
                      ? `${
                          !filtering && s.durationSharePct != null
                            ? s.durationSharePct < 1
                              ? "<1%"
                              : `${Math.round(s.durationSharePct)}%`
                            : shareOf(s.ms, effectiveTotalMs)
                        } of the sandbox's ${formatSpan(effectiveTotalMs)}`
                      : ""
                  }
                  placement="left"
                >
                  <Typography
                    sx={{
                      typography: "s3",
                      textAlign: "right",
                      whiteSpace: "nowrap",
                      fontVariantNumeric: "tabular-nums",
                      ...(s.id === slowestId && showShare
                        ? { color: "text.primary", fontWeight: 600 }
                        : { color: "text.tertiary" }),
                    }}
                  >
                    {s.status === "pending"
                      ? ""
                      : s.status === "running"
                        ? "now"
                        : formatSpan(s.ms)}
                  </Typography>
                </Tooltip>
              </ButtonBase>
              <Collapse
                in={isOpen}
                timeout={reduceMotion ? 0 : "auto"}
                unmountOnExit
                onEntered={() =>
                  lit &&
                  lineRefs.current[lit]?.scrollIntoView?.({ block: "center" })
                }
              >
                <Box sx={{ pb: 1, bgcolor: "background.neutral" }}>
                  {(filtering ? s.shown : s.lines).map((l) => {
                    let at = null;
                    if (l.ts) {
                      const parsedTs = Date.parse(l.ts);
                      if (Number.isFinite(parsedTs)) at = parsedTs;
                    }
                    if (at == null && startedAt != null && l.t != null) {
                      at = startedAt + l.t;
                    }
                    return (
                      <LogLine
                        key={l.id}
                        line={l}
                        at={at}
                        highlight={l.id === lit}
                        lineRef={(el) => {
                          lineRefs.current[l.id] = el;
                        }}
                      />
                    );
                  })}
                  {s.status === "running" && (
                    <Typography
                      sx={{
                        fontFamily: MONO,
                        fontSize: 12,
                        color: "text.disabled",
                        px: 1.5,
                        pt: 0.5,
                      }}
                    >
                      waiting for output…
                    </Typography>
                  )}
                  {/* Its lines are on a later page, or there are none. */}
                  {!filtering &&
                    s.status !== "running" &&
                    !s.lines?.length &&
                    (cursor == null ? (
                      <Typography
                        sx={{
                          typography: "s2",
                          color: "text.tertiary",
                          px: 1.5,
                          pt: 1,
                        }}
                      >
                        No lines were logged for this step.
                      </Typography>
                    ) : wanted.has(s.id) &&
                      onLoadMore &&
                      (loadingMore || askedCursor !== cursor) ? (
                      <Box sx={{ pt: 0.5 }}>
                        <StepLinesSkeleton />
                      </Box>
                    ) : (
                      onLoadMore && (
                        <Box sx={{ px: 1, pt: 0.5 }}>
                          <Button
                            size="small"
                            variant="text"
                            onClick={() => loadLines(s.id)}
                          >
                            Load its lines
                          </Button>
                        </Box>
                      )
                    ))}
                </Box>
              </Collapse>
            </Box>
          );
        })}
        {log?.live && steps.length === 0 && (
          <Typography
            sx={{
              fontFamily: MONO,
              fontSize: 12,
              color: "text.disabled",
              px: 1.5,
              py: 1.5,
            }}
          >
            waiting for output…
          </Typography>
        )}
        {filtering && !listed.length && (
          <Typography sx={{ typography: "s2", color: "text.tertiary", p: 2 }}>
            No lines match.
          </Typography>
        )}
        {log?.nextCursor != null && onLoadMore && (
          <Stack
            direction="row"
            justifyContent="center"
            sx={{
              p: 1.25,
              borderTop: listed.length > 0 ? "1px solid" : "none",
              borderColor: "divider",
            }}
          >
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={loadingMore}
              onClick={onLoadMore}
            >
              {loadingMore ? "Loading…" : "Load more"}
            </Button>
          </Stack>
        )}
      </Box>
    </Stack>
  );
}

LogViewer.propTypes = {
  log: PropTypes.object,
  focusLineId: PropTypes.string,
  hideFacts: PropTypes.bool,
  compact: PropTypes.bool,
  maxHeight: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  fill: PropTypes.bool,
  emptyText: PropTypes.string,
  loading: PropTypes.bool,
  error: PropTypes.oneOfType([PropTypes.object, PropTypes.string]),
  onDownload: PropTypes.func,
  onLoadMore: PropTypes.func,
  loadingMore: PropTypes.bool,
  onRetry: PropTypes.func,
  retrying: PropTypes.bool,
};
