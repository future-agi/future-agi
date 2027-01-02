import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Link, Stack, Tooltip, Typography } from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import { getTypeConfig } from "src/components/traceDetail/spanTypeConfig";
import {
  MAX_TRACE_ROWS,
  alignSpans,
  msText,
  ranElsewhere,
  traceScale,
  traceSpans,
} from "./whyBehaviour";

// The example pair as two span trees side by side, read from the trace
// detail of each run. Rows line up by the longest common run of span names:
// a span only one side has is a ghost row on the other ("not called"), a span
// whose model differs shows the change inline, an errored span is in the
// failure colour with a status dot, and spans alike on both sides fold into
// "n spans same". Each span's bar is on one time scale shared by both
// columns, so a shorter run looks shorter. At most MAX_TRACE_ROWS rows show;
// each column's "Open trace" opens the whole trace, and its title names the
// run as the transcript cards do.
//
// A session's side is the trace of one exchange, the marked turn's. A span
// the session ran in another exchange (a tool its session called, or one a
// tool reply in its transcript names) is not "not called": its ghost says
// it ran in another exchange.

const ROW_HEIGHT = 28;
const INDENT = 12;
const NOT_CALLED = "not called";
const ELSEWHERE = "in another exchange";

function Bar({ span, scale }) {
  if (span.depth === 0 || !scale) {
    return (
      <Typography
        variant="s3"
        sx={{
          color: "text.tertiary",
          textAlign: "right",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {msText(span.ms)}
      </Typography>
    );
  }
  const width = span.ms === null ? 0 : Math.max((span.ms / scale) * 100, 2);
  return (
    <Box
      aria-hidden
      sx={{ height: 6, borderRadius: "3px", bgcolor: "action.selected" }}
    >
      <Box
        data-testid="why-trace-bar"
        sx={{
          width: `${Math.min(width, 100)}%`,
          height: 1,
          borderRadius: "3px",
          bgcolor: span.error ? "status.danger.solid" : "text.disabled",
        }}
      />
    </Box>
  );
}

Bar.propTypes = {
  span: PropTypes.object.isRequired,
  scale: PropTypes.number,
};

const rowSx = (depth) => ({
  display: "grid",
  gridTemplateColumns: "minmax(0, 1fr) 72px 8px",
  columnGap: 1,
  alignItems: "center",
  height: ROW_HEIGHT,
  pl: `${8 + INDENT * (depth || 0)}px`,
  pr: 1,
});

function SpanRow({ row, side, scale, run }) {
  const span = row[side];
  if (row.folded) {
    return (
      <Box sx={rowSx(row.depth)} data-testid="why-trace-row" data-folded="true">
        <Typography variant="s3" sx={{ color: "text.tertiary" }}>
          {`${row.folded} spans same`}
        </Typography>
      </Box>
    );
  }
  if (!span) {
    const other = row[side === "a" ? "b" : "a"];
    const elsewhere = ranElsewhere(run, other.name);
    return (
      <Box
        data-testid="why-trace-row"
        data-ghost="true"
        data-elsewhere={elsewhere ? "true" : "false"}
        sx={{
          ...rowSx(other.depth),
          border: "1px dashed",
          borderColor: "border.strong",
          borderRadius: "4px",
          color: "text.tertiary",
        }}
      >
        <Stack direction="row" alignItems="center" gap={0.75} minWidth={0}>
          <Iconify
            aria-hidden
            icon={getTypeConfig(other.kind).mdiIcon}
            width={13}
          />
          <Typography variant="s1" noWrap>
            {other.name}
          </Typography>
        </Stack>
        <Typography variant="s3" noWrap>
          {elsewhere ? ELSEWHERE : NOT_CALLED}
        </Typography>
      </Box>
    );
  }
  const tip = [span.name, msText(span.ms), span.error && "error"]
    .filter(Boolean)
    .join(" · ");
  const diffs = side === "b" ? row.diffs : [];
  return (
    <Tooltip title={tip} placement="top-start" describeChild>
      <Box
        data-testid="why-trace-row"
        data-ghost="false"
        data-error={span.error ? "true" : "false"}
        tabIndex={0}
        sx={{
          ...rowSx(span.depth),
          borderRadius: "4px",
          bgcolor: row.diffs.length ? "action.selected" : "transparent",
        }}
      >
        <Stack direction="row" alignItems="center" gap={0.75} minWidth={0}>
          <Iconify
            aria-hidden
            icon={getTypeConfig(span.kind).mdiIcon}
            width={13}
            sx={{ color: "text.tertiary", flexShrink: 0 }}
          />
          <Typography
            variant="s1"
            noWrap
            sx={{ color: span.error ? "status.danger.fg" : "text.primary" }}
          >
            {span.name}
          </Typography>
          {diffs.map((diff) => (
            <Typography
              key={diff.key}
              variant="s3"
              noWrap
              data-testid="why-trace-diff"
              sx={{ color: "text.secondary", flexShrink: 1 }}
            >
              {`${diff.key} ${diff.a} → ${diff.b}`}
            </Typography>
          ))}
        </Stack>
        <Bar span={span} scale={scale} />
        {span.error ? (
          <Box
            aria-hidden
            sx={{
              width: 6,
              height: 6,
              borderRadius: "50%",
              bgcolor: "status.danger.solid",
            }}
          />
        ) : (
          <Box />
        )}
      </Box>
    </Tooltip>
  );
}

SpanRow.propTypes = {
  row: PropTypes.object.isRequired,
  side: PropTypes.oneOf(["a", "b"]).isRequired,
  scale: PropTypes.number,
  run: PropTypes.object,
};

function Column({ which, side, run, rows, hidden, scale, href, first }) {
  const label = run?.label ?? "";
  return (
    <Box
      data-testid={`why-trace-${which.toLowerCase()}`}
      sx={{
        p: 1.5,
        minWidth: 0,
        borderLeft: first ? "none" : "1px solid",
        borderColor: "divider",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{ mb: 1, minWidth: 0 }}
      >
        <Typography variant="m3" component="p">
          {which}
        </Typography>
        {label && (
          <Tooltip title={label}>
            <Typography
              variant="s3"
              noWrap
              tabIndex={0}
              data-testid="why-trace-label"
              sx={{ minWidth: 0, color: "text.tertiary" }}
            >
              {label}
            </Typography>
          </Tooltip>
        )}
      </Stack>
      <Stack gap={0.25} role="list" aria-label={`${which}, spans`}>
        {rows.map((row, index) => (
          <Box role="listitem" key={index}>
            <SpanRow row={row} side={side} scale={scale} run={run} />
          </Box>
        ))}
      </Stack>
      {hidden > 0 && (
        <Typography
          variant="s3"
          component="p"
          sx={{ mt: 0.5, color: "text.tertiary" }}
        >
          {`+${hidden} more`}
        </Typography>
      )}
      {href && (
        <Tooltip title="Tracing" describeChild>
          <Link
            component={RouterLink}
            to={href}
            variant="s1"
            underline="hover"
            aria-label={`Open the ${which.toLowerCase()} trace in Tracing`}
            sx={{ display: "inline-block", mt: 1 }}
          >
            Open trace
          </Link>
        </Tooltip>
      )}
    </Box>
  );
}

Column.propTypes = {
  which: PropTypes.string.isRequired,
  side: PropTypes.oneOf(["a", "b"]).isRequired,
  /** The run this column shows: its label, turns and tools. */
  run: PropTypes.object,
  rows: PropTypes.array.isRequired,
  hidden: PropTypes.number.isRequired,
  scale: PropTypes.number,
  href: PropTypes.string,
  first: PropTypes.bool,
};

export default function PairTraces({ pair, projectId, hrefs }) {
  const before = useGetTraceDetail(pair.before.traceId, { projectId });
  const after = useGetTraceDetail(pair.after.traceId, { projectId });

  if (before.isError || after.isError) {
    return (
      <ErrorState
        title="Could not load the traces"
        onRetry={() => {
          if (!before.isSuccess) before.refetch();
          if (!after.isSuccess) after.refetch();
        }}
      />
    );
  }
  if (before.isPending || after.isPending) {
    return <ContentSkeleton variant="panel" label="Loading the traces" />;
  }

  const a = traceSpans(before.data);
  const b = traceSpans(after.data);
  const rows = alignSpans(a, b);
  const shown = rows.slice(0, MAX_TRACE_ROWS);
  const hidden = rows.length - shown.length;
  const scale = traceScale(a, b);
  return (
    <Box
      data-testid="why-pair-traces"
      sx={{
        display: "grid",
        gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      <Column
        which="Before"
        side="a"
        run={pair.before}
        rows={shown}
        hidden={hidden}
        scale={scale}
        href={hrefs.before}
        first
      />
      <Column
        which="After"
        side="b"
        run={pair.after}
        rows={shown}
        hidden={hidden}
        scale={scale}
        href={hrefs.after}
      />
    </Box>
  );
}

PairTraces.propTypes = {
  /** examplePairOf(result), both sides with a trace id. */
  pair: PropTypes.shape({
    before: PropTypes.shape({ traceId: PropTypes.string.isRequired })
      .isRequired,
    after: PropTypes.shape({ traceId: PropTypes.string.isRequired }).isRequired,
  }).isRequired,
  /** The explanation's project, which the trace reads are pinned to. */
  projectId: PropTypes.string.isRequired,
  /** Where each column's "Open trace" goes. */
  hrefs: PropTypes.shape({
    before: PropTypes.string,
    after: PropTypes.string,
  }).isRequired,
};
