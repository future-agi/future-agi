import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Link, Stack, Typography } from "@mui/material";
import { useSearchParams } from "react-router-dom";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import {
  formatCost,
  formatLatency,
  formatTokenCount,
} from "src/sections/projects/LLMTracing/formatters";
import { usePromptWorkbenchContext } from "../WorkbenchContext";
import { finalAnswerOf } from "./OutputSection/PromptRunSteps";
import { parseThinkingContent } from "./OutputSection/thinkingUtils";

const MISSING = "—";

// "Rerun and compare" (trace drawer) opens the Playground with the source
// span in the URL: compareSpan, compareTrace and, when known, compareProject.
export function readSpanCompareSource(searchParams) {
  const spanId = searchParams.get("compareSpan");
  const traceId = searchParams.get("compareTrace");
  if (!spanId || !traceId) return null;
  return {
    spanId,
    traceId,
    projectId: searchParams.get("compareProject") || undefined,
  };
}

function findSpan(entries, spanId) {
  for (const entry of entries || []) {
    if (entry?.observation_span?.id === spanId) return entry.observation_span;
    const child = findSpan(entry?.children, spanId);
    if (child) return child;
  }
  return null;
}

// The answer text of an LLM span's output: plain text, an OpenAI message or
// completion, or a Gemini content; anything else as JSON.
export function spanOutputText(output) {
  if (output === null || output === undefined || output === "") return "";
  let parsed = output;
  if (typeof output === "string") {
    try {
      parsed = JSON.parse(output);
    } catch {
      return output;
    }
  }
  if (typeof parsed !== "object" || parsed === null) return String(parsed);
  if (typeof parsed.content === "string") return parsed.content;
  const choice = parsed.choices?.[0]?.message?.content;
  if (typeof choice === "string") return choice;
  if (Array.isArray(parsed.content?.parts))
    return parsed.content.parts.map((p) => p?.text || "").join("\n");
  return JSON.stringify(parsed, null, 2);
}

const isMissing = (value) =>
  value === null ||
  value === undefined ||
  value === "" ||
  Number.isNaN(Number(value));

const show = (value, format) => (isMissing(value) ? MISSING : format(value));

function spanMetrics(span) {
  return {
    latencyMs: span?.latency_ms ?? span?.latency,
    promptTokens: span?.prompt_tokens,
    completionTokens: span?.completion_tokens,
    totalTokens: span?.total_tokens,
    cost: span?.cost,
  };
}

// The Playground keeps response_time in ms for new runs and in seconds for
// runs saved before the unit was recorded (see OutputMeta).
function runMetrics(metadata = {}) {
  const time = metadata.responseTime;
  return {
    latencyMs: isMissing(time)
      ? undefined
      : metadata.responseTimeUnit === "ms"
        ? Number(time)
        : Number(time) * 1000,
    promptTokens: metadata.promptTokens,
    completionTokens: metadata.completionTokens,
    totalTokens: metadata.tokens,
    cost: metadata.cost,
  };
}

const METRICS = [
  { id: "latency", label: "Latency", key: "latencyMs", format: formatLatency },
  {
    id: "prompt-tokens",
    label: "Prompt tokens",
    key: "promptTokens",
    format: formatTokenCount,
  },
  {
    id: "completion-tokens",
    label: "Completion tokens",
    key: "completionTokens",
    format: formatTokenCount,
  },
  {
    id: "total-tokens",
    label: "Total tokens",
    key: "totalTokens",
    format: formatTokenCount,
  },
  { id: "cost", label: "Cost", key: "cost", format: (v) => formatCost(v) },
];

function CompareColumn({ label, metrics, text, hint }) {
  return (
    <Box
      component="section"
      aria-label={label}
      sx={{
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        gap: 1,
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
      }}
    >
      <Typography typography="m3" color="text.primary">
        {label}
      </Typography>
      <Stack direction="row" flexWrap="wrap" columnGap={2} rowGap={0.5}>
        {METRICS.map(({ id, label: metricLabel, key, format }) => (
          <Stack
            key={id}
            direction="row"
            gap={0.5}
            alignItems="baseline"
            data-testid={`metric-${id}`}
          >
            <Typography typography="s3" color="text.tertiary">
              {metricLabel}
            </Typography>
            <Typography typography="s1" color="text.primary">
              {metrics ? show(metrics[key], format) : MISSING}
            </Typography>
          </Stack>
        ))}
      </Stack>
      {hint ? (
        <Typography typography="s1" color="text.secondary">
          {hint}
        </Typography>
      ) : (
        <Typography
          typography="s1"
          color="text.primary"
          component="div"
          sx={{
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
            maxHeight: 240,
            overflow: "auto",
          }}
        >
          {text || MISSING}
        </Typography>
      )}
    </Box>
  );
}

CompareColumn.propTypes = {
  label: PropTypes.string.isRequired,
  metrics: PropTypes.object,
  text: PropTypes.string,
  hint: PropTypes.string,
};

// The answer the output pane shows for a run: the final reply when the run
// has steps, with any thinking block left out.
function runAnswerText(run) {
  const steps = run?.metadata?.steps;
  const answer = (steps?.length ? finalAnswerOf(steps) : null) ?? run?.text;
  return parseThinkingContent(answer).content;
}

export function SpanRerunComparePanel({ source, run, running }) {
  const { data, isLoading, isError } = useGetTraceDetail(source.traceId, {
    projectId: source.projectId,
  });
  const span = useMemo(
    () => findSpan(data?.observation_spans, source.spanId),
    [data, source.spanId],
  );
  const projectId = source.projectId || data?.trace?.project;
  const spanHref = projectId
    ? `/dashboard/observe/${projectId}/trace/${source.traceId}?span_id=${encodeURIComponent(source.spanId)}`
    : null;

  let original;
  if (isLoading) {
    original = <ContentSkeleton variant="panel" label="Loading source span" />;
  } else if (isError || !span) {
    original = (
      <CompareColumn
        label="Original output"
        hint="Couldn't load the source span"
      />
    );
  } else {
    original = (
      <CompareColumn
        label="Original output"
        metrics={spanMetrics(span)}
        text={spanOutputText(span.output)}
      />
    );
  }

  let fresh;
  if (running) {
    fresh = <CompareColumn label="New output" hint="Running…" />;
  } else if (!run) {
    fresh = (
      <CompareColumn label="New output" hint="Run the prompt to compare." />
    );
  } else if (run.failed !== undefined) {
    fresh = (
      <CompareColumn
        label="New output"
        hint={`Run failed: ${run.failed || "unknown error"}`}
      />
    );
  } else if (run.stopped) {
    fresh = (
      <CompareColumn
        label="New output"
        hint="Run stopped before it finished."
      />
    );
  } else {
    fresh = (
      <CompareColumn
        label="New output"
        metrics={runMetrics(run.output.metadata)}
        text={runAnswerText(run.output)}
      />
    );
  }

  return (
    <Box
      aria-label="Compare with source span"
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Stack direction="row" alignItems="center" gap={1}>
        <Typography typography="m3" color="text.primary" sx={{ flex: 1 }}>
          Compare with source span
        </Typography>
        {spanHref ? (
          <Link
            component={RouterLink}
            href={spanHref}
            typography="s1"
            sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
          >
            View source span
            <Iconify icon="solar:arrow-right-up-linear" width={14} />
          </Link>
        ) : null}
      </Stack>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
          gap: 1.5,
        }}
      >
        {original}
        {fresh}
      </Box>
    </Box>
  );
}

SpanRerunComparePanel.propTypes = {
  source: PropTypes.shape({
    spanId: PropTypes.string.isRequired,
    traceId: PropTypes.string.isRequired,
    projectId: PropTypes.string,
  }).isRequired,
  // What the run on this page ended with (see runOutcome).
  run: PropTypes.shape({
    failed: PropTypes.string,
    stopped: PropTypes.bool,
    output: PropTypes.object,
  }),
  running: PropTypes.bool,
};

const STILL_STREAMING = new Set(["started", "running"]);

// How a run that has ended shows: its failure (it could not start, or the
// stream or backend reported an error), stopped (it ended before its answer
// completed: Stop generating, or a run cancelled before it began), or its
// answer. A stopped run's partial text is not shown: it has no metrics and
// is not an answer to compare with the span's.
function runOutcome(result) {
  const output = result?.output?.[0];
  if (result?.error) return { failed: String(result.error) };
  if (output?.status === "error") return { failed: output.text || "" };
  if (!output || STILL_STREAMING.has(output.status)) return { stopped: true };
  return { output };
}

// The Playground's compare panel: shown only when the Playground was opened
// from a span with "Rerun and compare". The new side is the Playground's own
// latest run (the normal run path); nothing here runs a model.
export default function PlaygroundSpanCompare() {
  const [searchParams] = useSearchParams();
  const source = useMemo(
    () => readSpanCompareSource(searchParams),
    [searchParams],
  );
  const { results, promptGeneratingStatus } = usePromptWorkbenchContext();
  const latest = results?.[0];
  // The run's own loading status, as the output pane reads it: every way a
  // run ends (completed, a stream or backend error, Stop, a run that cannot
  // start) clears it. isAnimating is only the typing animation and stays set
  // after a stream error.
  const running = Boolean(promptGeneratingStatus?.[0]);
  const output = latest?.output?.[0];
  // Only a run started on this page is compared: an output loaded with a
  // saved prompt or another version is not the rerun. The result a run ends
  // with is kept, and shown while it is still current.
  const [awaitingRun, setAwaitingRun] = useState(false);
  const [ended, setEnded] = useState(null);
  useEffect(() => {
    if (running) {
      setAwaitingRun(true);
      setEnded(null);
    } else if (awaitingRun) {
      setAwaitingRun(false);
      setEnded({ result: latest, output });
    }
  }, [running, awaitingRun, latest, output]);
  if (!source) return null;

  const current =
    ended &&
    (ended.result === latest ||
      (output &&
        (ended.output === output ||
          (ended.output?.id != null && ended.output.id === output.id))));

  return (
    <Box sx={{ flexShrink: 0, maxHeight: "45%", overflow: "auto", pb: 1 }}>
      <SpanRerunComparePanel
        source={source}
        run={current && !running ? runOutcome(latest) : null}
        running={running}
      />
    </Box>
  );
}
