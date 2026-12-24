import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { keyframes, useTheme } from "@mui/material/styles";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import ContentUnavailableChip from "src/components/traceDetailDrawer/ContentUnavailableChip";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { answerText, isFailure } from "../instantEvalAnswers";
import { formatWhen, unitMeta } from "../instantEvalUnits";
import { answerColor } from "../results/answerColors";
import { answerState } from "./viz";
import {
  HUB_FIRST_ROWS,
  HUB_MORE_ROWS,
  answerReason,
  facetLine,
} from "./askFormat";

// The table never holds more rows than this; past it, export them.
const TABLE_MAX_ROWS = 1500;
// More questions than this share one column.
const MAX_ANSWER_COLUMNS = 3;

const pulse = keyframes`
  0%, 100% { opacity: 0.35; }
  50% { opacity: 1; }
`;

const percent = (value) => `${Math.round(value * 100)}%`;

// A user's answer is the most common one across their sessions: "4 of 5
// sessions" says how many gave it, of the sessions Jev read; the title
// lists every answer they got. A tie is low-confidence, and says why.
function sessionsBehind(entry, answer) {
  const counts = entry?.counts;
  if (!counts || typeof counts !== "object") return null;
  const n = Object.values(counts).reduce((sum, v) => sum + (v || 0), 0);
  if (!n) return null;
  const k = counts[answer] || 0;
  const answers = Object.entries(counts)
    .filter(([, v]) => v > 0)
    .sort((a, b) => b[1] - a[1]);
  const all = answers
    .map(([label, v]) => `${answerText(label)} ${v}`)
    .join(" · ");
  return {
    text: `${k} of ${n} session${n === 1 ? "" : "s"}`,
    title: `Sessions read: ${all}`,
    tied: answers.some(
      ([label, v]) => label !== answer && !isFailure(label) && v === k,
    ),
    all,
  };
}

function AnswerCell({ record, question, isUser, showReason = false }) {
  const theme = useTheme();
  const { state, answer, unsure, confidence } = answerState(
    record,
    question.configId,
  );
  // Inside the hub, hovering the answer gives Jev's reason for it.
  const reason =
    showReason && state === "answered"
      ? answerReason(record, question.configId)
      : "";
  const behind =
    isUser && state === "answered" && !isFailure(answer)
      ? sessionsBehind(record.answers?.[question.configId], answer)
      : null;
  if (state === "waiting" || state === "reading")
    return (
      <Typography
        variant="caption"
        color="text.disabled"
        sx={
          state === "reading"
            ? {
                animation: `${pulse} 1.6s ease-in-out infinite`,
                "@media (prefers-reduced-motion: reduce)": {
                  animation: "none",
                },
              }
            : undefined
        }
      >
        {state === "reading" ? "Reading…" : "Not yet"}
      </Typography>
    );
  return (
    <Stack
      direction="row"
      spacing={0.75}
      alignItems="baseline"
      sx={{ flexWrap: "wrap" }}
    >
      <Box
        sx={{
          width: 8,
          height: 8,
          borderRadius: "2px",
          flexShrink: 0,
          bgcolor: answerColor(question, answer, theme),
          opacity: unsure ? 0.5 : 1,
        }}
      />
      {reason ? (
        <Tooltip
          arrow
          describeChild
          placement="top-start"
          title={`Why Jev answered this: ${reason}`}
        >
          <Typography
            variant="body2"
            fontWeight={600}
            tabIndex={0}
            color="text.primary"
            sx={{
              lineHeight: 1.3,
              wordBreak: "break-word",
              cursor: "help",
              borderBottom: "1px dotted",
              borderColor: "divider",
            }}
          >
            {answerText(answer)}
          </Typography>
        </Tooltip>
      ) : (
        <Typography
          variant="body2"
          fontWeight={600}
          title={answerText(answer)}
          color={state === "answered" ? "text.primary" : "text.secondary"}
          sx={{ lineHeight: 1.3, wordBreak: "break-word" }}
        >
          {answerText(answer)}
        </Typography>
      )}
      {behind && (
        <Typography
          variant="caption"
          color="text.secondary"
          title={behind.title}
          sx={{
            lineHeight: 1.3,
            whiteSpace: "nowrap",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          · {behind.text}
        </Typography>
      )}
      {unsure && (
        <Tooltip
          title={
            behind?.tied
              ? `Tied across sessions (${behind.all}), so it counts as low-confidence`
              : `Jev was unsure (${percent(confidence)} confident)`
          }
        >
          <Box component="span" sx={{ display: "inline-flex" }}>
            <Iconify
              icon="solar:question-circle-linear"
              width={13}
              sx={{ color: "status.warning.solid" }}
              aria-label="Jev was unsure"
            />
          </Box>
        </Tooltip>
      )}
    </Stack>
  );
}

AnswerCell.propTypes = {
  record: PropTypes.object.isRequired,
  question: PropTypes.object.isRequired,
  isUser: PropTypes.bool,
  showReason: PropTypes.bool,
};

/**
 * The rows behind the charts, newest first, a page at a time from the
 * server: when, who, what the row was about, and each answer. The filter
 * chip names what the charts selected; Export writes every selected row.
 * A user question lists users, each with the answer their sessions most
 * often got and how many did; it exports them, or their sessions
 * (`onExport({ sessions: true })`). A click opens the row in its view.
 */
export default function AskRowsTable({
  records,
  questions,
  unit,
  onOpen,
  filterLabel,
  onClearFilter,
  total,
  runTotal,
  loading,
  counting = false,
  waiting = false,
  paused = false,
  error,
  onRetry,
  hasMore,
  loadingMore,
  onLoadMore,
  onExport,
  sectionRef,
  resetKey,
}) {
  const meta = unitMeta(unit);
  const { inHub } = useInsightsHub();
  const isUser = unit === "users";
  const answerColumns = questions.slice(0, MAX_ANSWER_COLUMNS);
  const count = total ?? records.length;
  // While a new selection's rows are read, the count on screen is the last
  // selection's: say it is being counted instead.
  const heading = counting
    ? `Counting ${meta.plural}…`
    : filterLabel && runTotal != null
      ? `${count.toLocaleString()} of ${runTotal.toLocaleString()} ${meta.plural}`
      : `${count.toLocaleString()} ${count === 1 ? meta.noun : meta.plural}`;
  const full = records.length >= TABLE_MAX_ROWS;
  // Hub only: the first 10 rows, then 25 more a click (the server still
  // sends its pages of 50 behind them), back to the first 10 on every change
  // of selection (`resetKey`), clearing it included, in the same render.
  const pageKey = resetKey ?? filterLabel;
  const [shown, setShown] = useState({ key: pageKey, rows: HUB_FIRST_ROWS });
  if (shown.key !== pageKey) setShown({ key: pageKey, rows: HUB_FIRST_ROWS });
  const visible = shown.key === pageKey ? shown.rows : HUB_FIRST_ROWS;
  const limit = inHub ? Math.min(visible, TABLE_MAX_ROWS) : TABLE_MAX_ROWS;
  // The rows on screen: fewer than `limit` while (or after failing) to read
  // the next page.
  const onScreen = Math.min(limit, records.length);
  const canShowMore =
    inHub &&
    onScreen < TABLE_MAX_ROWS &&
    (onScreen < records.length || hasMore);
  // "Show 25 more", or fewer when fewer are left.
  const left =
    (hasMore ? Math.max(count, records.length) : records.length) - onScreen;
  const moreCount = Math.min(
    HUB_MORE_ROWS,
    TABLE_MAX_ROWS - onScreen,
    left > 0 ? left : HUB_MORE_ROWS,
  );
  const showMore = () => {
    const next = Math.min(onScreen + HUB_MORE_ROWS, TABLE_MAX_ROWS);
    setShown({ key: pageKey, rows: next });
    // Past the rows loaded so far, read the server's next page (again, if
    // it failed).
    if (next > records.length && hasMore) onLoadMore?.();
  };
  // Inside the hub the columns read as the design names them: Time, User,
  // First message (the row's first user message) and Answer.
  const firstColumn = inHub ? "Time" : "When";
  const rowColumn = isUser
    ? "User"
    : inHub && unit !== "spans"
      ? "First message"
      : `${meta.noun[0].toUpperCase()}${meta.noun.slice(1)}`;

  return (
    // On the page with hairline rows, no card around it (design system ·
    // table container).
    <Box
      component="section"
      ref={sectionRef}
      aria-label={`${meta.title} asked about`}
      sx={{ scrollMarginTop: 16 }}
    >
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1.25 }}>
        <Typography variant="m3" component="h2" fontWeight={500}>
          {inHub ? "Answers" : meta.title}
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          noWrap
          title={inHub && filterLabel ? filterLabel : undefined}
          sx={{ fontVariantNumeric: "tabular-nums", minWidth: 0 }}
        >
          {heading}
          {inHub && filterLabel ? ` · ${filterLabel}` : ""}
        </Typography>
        {inHub && filterLabel && (
          <Button
            size="small"
            color="inherit"
            onClick={onClearFilter}
            sx={{ flexShrink: 0 }}
          >
            Show all
          </Button>
        )}
        {filterLabel && !inHub && (
          <Chip
            size="small"
            label={filterLabel}
            onDelete={onClearFilter}
            title={filterLabel}
            sx={{ maxWidth: 420 }}
          />
        )}
        <Box sx={{ flex: 1 }} />
        {onExport && (
          <Button
            size="small"
            color="inherit"
            startIcon={<Iconify icon="solar:download-linear" width={14} />}
            onClick={() => onExport()}
            disabled={!count}
            title={isUser ? "A line per user" : undefined}
          >
            Export CSV
          </Button>
        )}
        {onExport && isUser && (
          <Button
            size="small"
            color="inherit"
            startIcon={<Iconify icon="solar:download-linear" width={14} />}
            onClick={() => onExport({ sessions: true })}
            disabled={!count}
            title="A line per session read, for these users"
          >
            Export sessions
          </Button>
        )}
      </Stack>
      <Box sx={{ overflowX: "auto" }}>
        <Table size="small" sx={{ tableLayout: "fixed", minWidth: 760 }}>
          <TableHead>
            <TableRow>
              <TableCell sx={{ width: 132 }}>{firstColumn}</TableCell>
              {!isUser && <TableCell sx={{ width: 150 }}>User</TableCell>}
              <TableCell>{rowColumn}</TableCell>
              {answerColumns.map((question, index) => (
                <TableCell
                  key={question.configId || index}
                  sx={{ width: answerColumns.length > 1 ? 120 : 150 }}
                  title={question.question}
                >
                  {answerColumns.length > 1 ? `Answer ${index + 1}` : "Answer"}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {loading &&
              !records.length &&
              [0, 1, 2].map((key) => (
                <TableRow key={`loading-${key}`}>
                  <TableCell colSpan={3 + answerColumns.length}>
                    <Skeleton variant="text" />
                  </TableCell>
                </TableRow>
              ))}
            {records.slice(0, limit).map((record) => (
              <TableRow
                key={record.id}
                hover
                onClick={() => onOpen(record.id)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") onOpen(record.id);
                }}
                tabIndex={0}
                sx={{ cursor: "pointer", verticalAlign: "top" }}
              >
                <TableCell
                  sx={{ color: "text.secondary", whiteSpace: "nowrap" }}
                >
                  {record.time ? formatWhen(record.time) : "–"}
                </TableCell>
                {!isUser && (
                  <TableCell>
                    <Typography variant="body2" noWrap title={record.user_id}>
                      {record.user_id || "–"}
                    </Typography>
                  </TableCell>
                )}
                <TableCell>
                  {/* A row whose input could not be read has no excerpt
                      (its label shows) and is marked; a user's marker is
                      their latest session's. */}
                  <Stack direction="row" alignItems="flex-start" spacing={0.5}>
                    <Typography
                      variant="body2"
                      fontWeight={isUser ? 600 : 400}
                      sx={{
                        display: "-webkit-box",
                        WebkitLineClamp: 2,
                        WebkitBoxOrient: "vertical",
                        overflow: "hidden",
                        wordBreak: "break-word",
                        minWidth: 0,
                      }}
                    >
                      {isUser
                        ? record.user_id || record.label || record.id
                        : record.excerpt || record.label || "Reading the row…"}
                    </Typography>
                    <ContentUnavailableChip
                      sides={record.content_unavailable}
                      subject={isUser ? "session" : meta.noun}
                      compact
                      previewShown={false}
                    />
                  </Stack>
                  <Typography
                    variant="caption"
                    color="text.disabled"
                    noWrap
                    component="p"
                  >
                    {[
                      isUser && record.excerpt && `Latest: ${record.excerpt}`,
                      isUser &&
                        record.sessions != null &&
                        `${record.sessions} session${record.sessions === 1 ? "" : "s"}`,
                      facetLine(record.facets),
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </Typography>
                </TableCell>
                {answerColumns.map((question, index) => (
                  <TableCell key={question.configId || index}>
                    <AnswerCell
                      record={record}
                      question={question}
                      isUser={isUser}
                      showReason={inHub}
                    />
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Box>
      {!records.length && !loading && error && (
        <ErrorState
          role="alert"
          title={`These ${meta.plural} couldn't be loaded.`}
          onRetry={onRetry ? () => onRetry() : undefined}
        />
      )}
      {!records.length && !loading && !error && waiting && (
        <Typography
          variant="body2"
          color="text.secondary"
          role="status"
          sx={{ px: 1.5, py: 2.5 }}
        >
          {paused
            ? `Resume the run to start reading ${meta.plural}.`
            : `Answers will appear here as Jev reads each ${meta.noun}.`}
        </Typography>
      )}
      {!records.length && !loading && !error && !waiting && (
        <EmptyState
          variant="no-results"
          icon="solar:magnifer-linear"
          title={`No ${meta.plural} match.`}
          onClearFilters={filterLabel ? onClearFilter : undefined}
        />
      )}
      {canShowMore && (
        <Box sx={{ px: 0.5, py: 1 }}>
          {/* Its tooltip says how many rows are left, as the design does. */}
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={loadingMore}
            onClick={showMore}
            title={left > 0 ? `${left.toLocaleString()} more` : undefined}
            startIcon={
              loadingMore ? (
                <CircularProgress size={14} color="inherit" />
              ) : null
            }
          >
            Show {moreCount} more
          </Button>
        </Box>
      )}
      {!inHub && hasMore && !full && (
        <Box sx={{ px: 0.5, py: 1 }}>
          <Button
            size="small"
            disabled={loadingMore}
            onClick={() => onLoadMore?.()}
            startIcon={
              loadingMore ? (
                <CircularProgress size={14} color="inherit" />
              ) : null
            }
          >
            Show {Math.min(50, count - records.length).toLocaleString()} more
            {" · "}
            {records.length.toLocaleString()} of {count.toLocaleString()} shown
          </Button>
        </Box>
      )}
      {hasMore && full && limit >= TABLE_MAX_ROWS && (
        <Typography
          variant="caption"
          color="text.secondary"
          component="p"
          sx={{ px: 1.5, py: 1.25 }}
        >
          Showing the first {TABLE_MAX_ROWS.toLocaleString()}. Export CSV for
          all {count.toLocaleString()}, or narrow them on the charts.
        </Typography>
      )}
    </Box>
  );
}

AskRowsTable.propTypes = {
  records: PropTypes.array.isRequired,
  questions: PropTypes.array.isRequired,
  unit: PropTypes.string.isRequired,
  onOpen: PropTypes.func.isRequired,
  filterLabel: PropTypes.string,
  onClearFilter: PropTypes.func,
  total: PropTypes.number,
  runTotal: PropTypes.number,
  loading: PropTypes.bool,
  // A new selection's rows are being read: the count shown is not its own.
  counting: PropTypes.bool,
  // The run hasn't finished: no rows yet means none read so far.
  waiting: PropTypes.bool,
  // With `waiting`: the run is paused or stalled, so nothing more is read
  // until it is resumed.
  paused: PropTypes.bool,
  error: PropTypes.bool,
  onRetry: PropTypes.func,
  hasMore: PropTypes.bool,
  loadingMore: PropTypes.bool,
  onLoadMore: PropTypes.func,
  onExport: PropTypes.func,
  // The table's section, for the page to scroll to.
  sectionRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
  // In the hub, a new value shows the first 10 rows again (the selection);
  // by default `filterLabel`.
  resetKey: PropTypes.any,
};
