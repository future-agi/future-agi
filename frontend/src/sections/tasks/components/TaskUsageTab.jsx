/* eslint-disable react/prop-types */
import {
  Box,
  Button,
  Chip,
  IconButton,
  MenuItem,
  Select,
  Skeleton,
  Slide,
  Tooltip,
  Typography,
  useMediaQuery,
  useTheme,
  ButtonBase,
} from "@mui/material";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import CellMarkdown from "src/sections/common/CellMarkdown";
import PropTypes from "prop-types";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { alpha } from "@mui/material/styles";
import Editor from "@monaco-editor/react";
import { DataTable, DataTablePagination } from "src/components/data-table";
import EmptyContent from "src/components/empty-content";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import DateTimeRangePicker from "src/sections/projects/DateTimeRangePicker";

import { useTaskUsageChart, useTaskUsageLogs } from "../hooks/useTaskUsage";
import { DATE_OPTION, DEFAULT_USAGE_PERIOD } from "../constants";
import UsageChart from "src/sections/evals/components/UsageChart";
import { JsonValueTree } from "src/sections/evals/components/DatasetTestMode";
import { classifyTaskError } from "src/sections/common/EvalsTasks/classifyTaskError";
import PartialInputWarningDetails from "src/sections/common/EvalsTasks/PartialInputWarningDetails";
import { PARTIAL_INPUT_WARNING_TYPE } from "src/sections/common/EvalsTasks/warningTypes";
import { isEditableElement } from "src/utils/keyboardUtils";
import { formatTraceTimestamp, toValidDate } from "src/utils/format-time";
import { parsePythonReprIfNeeded } from "src/sections/develop-detail/DataTab/common";
import { DATE_OPTION_TO_PERIOD } from "src/sections/evals/Helpers/evalUsageColumns";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";
import { copyToClipboard } from "src/utils/utils";
import { enqueueSnackbar } from "src/components/snackbar";
import TaskRunTraceDrawer from "./TaskRunTraceDrawer";
import {
  findAdjacentTraceRunIndex,
  getRunSpanId,
  getRunTraceId,
} from "../taskRunTrace";

// ── Inline stat ──
const StatPill = ({ label, value }) => (
  <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
    <Typography
      variant="caption"
      color="text.secondary"
      sx={{ fontSize: "11px" }}
    >
      {label}:
    </Typography>
    <Typography variant="caption" fontWeight={600} sx={{ fontSize: "11px" }}>
      {value}
    </Typography>
  </Box>
);

// ── Score chip ──
const ScoreCell = ({ value }) => {
  if (value == null)
    return (
      <Typography
        component="span"
        variant="body2"
        color="text.disabled"
        sx={{ fontSize: "11px" }}
      >
        —
      </Typography>
    );
  // Same bands as the eval Usage tab: 0.7 and up passes, below 0.3 fails.
  if (typeof value === "number")
    return (
      <StatusBadge
        role={value >= 0.7 ? "success" : value >= 0.3 ? "warning" : "danger"}
        label={value.toFixed(2)}
        variant="badge"
        dot={false}
        size="sm"
      />
    );
  return (
    <Typography component="span" variant="body2" color="text.primary">
      {String(value)}
    </Typography>
  );
};

const RunScore = ({ run }) => {
  const { score, result } = run;
  if (score != null || result == null) return <ScoreCell value={score} />;

  const parsed = parsePythonReprIfNeeded(result);
  const resultScore =
    parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? parsed.score
      : null;
  return <ScoreCell value={resultScore} />;
};

const RunResult = ({ run, compact = false }) => {
  const raw = run.result;
  if (!raw) return null;
  const parsed = parsePythonReprIfNeeded(raw);
  const v =
    parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? parsed.choice ?? parsed.score ?? raw
      : parsed;
  const isPassed = v === "Passed" || v === "Pass";
  const isFailed = v === "Failed" || v === "Fail";
  const isError = v === "Error";
  const partialWarning = run.warnings?.find(
    (w) => w?.type === PARTIAL_INPUT_WARNING_TYPE,
  );
  return (
    <Box
      component="span"
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.5,
        ...(compact && { minWidth: 0, maxWidth: "100%" }),
      }}
    >
      <Chip
        component="span"
        label={v}
        title={compact ? String(v) : undefined}
        sx={compact ? { maxWidth: "100%" } : undefined}
        size="small"
        color={isPassed ? "success" : isFailed || isError ? "error" : "default"}
        variant="outlined"
      />
      {partialWarning && (
        <Tooltip
          title={
            partialWarning.message ||
            "Eval ran with some inputs empty. Result may be less reliable. Ignore if this is intentional."
          }
          arrow
        >
          <Iconify
            icon="solar:danger-triangle-bold"
            width={13}
            sx={{ color: "warning.main", cursor: "help" }}
          />
        </Tooltip>
      )}
    </Box>
  );
};

const RunTime = ({ value, compact = false }) => {
  const date = toValidDate(value);
  if (!date) return compact ? "—" : null;
  return (
    <Typography
      component="time"
      dateTime={date.toISOString()}
      variant="body2"
      noWrap={!compact}
      sx={{
        fontSize: "11px",
        color: compact ? "text.secondary" : "text.disabled",
      }}
    >
      {formatTraceTimestamp(date)}
    </Typography>
  );
};

const CompactRun = ({ run, tabIndex, onClick }) => (
  <ButtonBase
    tabIndex={tabIndex}
    onClick={(event) => {
      event.stopPropagation();
      onClick(run);
    }}
    sx={{
      width: "100%",
      minWidth: 0,
      flexDirection: "column",
      alignItems: "flex-start",
      textAlign: "left",
      gap: 0.5,
      "&.Mui-focusVisible": {
        outline: "2px solid",
        outlineColor: "primary.main",
        outlineOffset: 2,
      },
    }}
  >
    <Typography
      component="span"
      variant="body2"
      fontWeight={600}
      noWrap
      title={run.eval_name}
      sx={{ maxWidth: "100%" }}
    >
      {run.eval_name || "Evaluation run"}
    </Typography>
    <Box
      component="span"
      sx={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: 1,
        minWidth: 0,
        maxWidth: "100%",
      }}
    >
      <Typography variant="caption" color="text.secondary">
        Result
      </Typography>
      {run.result ? <RunResult run={run} compact /> : "—"}
      <RunScore run={run} />
    </Box>
    <Box
      component="span"
      sx={{ display: "flex", alignItems: "baseline", gap: 1 }}
    >
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ flexShrink: 0 }}
      >
        Ran at
      </Typography>
      <RunTime value={run.created_at} compact />
    </Box>
  </ButtonBase>
);

// ── Columns ──
// Lean version of EvalUsageTab columns. Tasks add an "Eval" chip column
// since a task can run multiple evals (eval-usage tab is implicitly
// scoped to one template, so it doesn't need this).
const useDesktopColumns = () =>
  useMemo(
    () => [
      {
        id: "indicator",
        accessorKey: "score",
        header: "",
        size: 4,
        enableSorting: false,
        cell: ({ getValue, row }) => {
          const v = getValue();
          const isError = row.original.status === "error";
          const color = isError
            ? "error.main"
            : v == null
              ? "transparent"
              : typeof v === "number"
                ? v >= 0.7
                  ? "success.main"
                  : v >= 0.3
                    ? "warning.main"
                    : "error.main"
                : "text.disabled";
          return (
            <Box
              sx={{
                width: 3,
                height: 28,
                borderRadius: 1,
                backgroundColor: color,
              }}
            />
          );
        },
      },
      {
        id: "score",
        accessorKey: "score",
        header: "Score",
        size: 80,
        cell: ({ row }) => <RunScore run={row.original} />,
      },
      {
        id: "result",
        accessorKey: "result",
        header: "Result",
        size: 100,
        cell: ({ row }) => <RunResult run={row.original} />,
      },
      {
        id: "eval_name",
        accessorKey: "eval_name",
        header: "Eval",
        size: 140,
        cell: ({ getValue }) => {
          const v = getValue();
          if (!v) return null;
          return (
            <Tooltip title={v}>
              <Chip
                label={v}
                size="small"
                variant="outlined"
                sx={{
                  maxWidth: 130,
                  "& .MuiChip-label": {
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  },
                }}
              />
            </Tooltip>
          );
        },
      },
      {
        id: "input",
        accessorKey: "input",
        header: "Input",
        meta: { flex: 2 },
        minSize: 200,
        cell: ({ getValue }) => (
          <Typography
            variant="body2"
            noWrap
            sx={{ fontSize: "11px", color: "text.secondary" }}
          >
            {getValue() || "—"}
          </Typography>
        ),
      },
      {
        id: "reason",
        accessorKey: "reason",
        header: "Reason",
        meta: { flex: 1.5 },
        minSize: 150,
        cell: ({ getValue }) => (
          <Typography
            variant="body2"
            noWrap
            sx={{
              fontSize: "11px",
              color: "text.secondary",
              fontStyle: "italic",
            }}
          >
            {getValue() || "—"}
          </Typography>
        ),
      },
      {
        id: "createdAt",
        accessorKey: "created_at",
        header: "Ran at",
        size: 260,
        cell: ({ getValue }) => <RunTime value={getValue()} />,
      },
    ],
    [],
  );

// ── Detail row ──
// Lightweight wrapper around JsonValueTree that owns its own
// expand/collapse state, so each row in the panel keeps its tree state
// independently as the user clicks around.
const ExpandableJson = ({ value }) => {
  const [expanded, setExpanded] = useState(false);
  return (
    <JsonValueTree
      value={value}
      expanded={expanded}
      onToggle={() => setExpanded((v) => !v)}
    />
  );
};

ExpandableJson.propTypes = {
  // Value can be anything — string, number, dict, list, null. The
  // JsonValueTree component handles each kind.
  // eslint-disable-next-line react/forbid-prop-types
  value: PropTypes.any,
};

const DetailRow = ({
  label,
  value,
  dateTime,
  color,
  chip,
  chipColor,
  mono,
  copyable,
}) => {
  // If value is a non-null object/array, render it through JsonValueTree
  // so users can drill into nested keys (e.g. `prompt.messages.0.content`)
  // instead of seeing "[object Object]". Strings, numbers, booleans, and
  // null still render as plain text.

  const isResultRow =
    typeof label === "string" && label.trim().toLowerCase() === "result";
  // The result may arrive as a string like "{'score': 0.0, 'choice': 'Low'}"
  // — parse it, then surface the choice/score rather than the literal text.
  const parsedValue = isResultRow ? parsePythonReprIfNeeded(value) : value;
  const resolvedValue =
    isResultRow &&
    parsedValue &&
    typeof parsedValue === "object" &&
    !Array.isArray(parsedValue)
      ? parsedValue.choice ?? parsedValue.score ?? parsedValue
      : parsedValue;
  const isJsonValue =
    !chip &&
    resolvedValue !== null &&
    resolvedValue !== undefined &&
    typeof resolvedValue === "object";
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "flex-start",
        py: 0.75,
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <CustomTooltip
        show
        title={label}
        placement="top-start"
        enterDelay={300}
        size="small"
      >
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{
            width: 90,
            flexShrink: 0,
            pt: 0.25,
            pr: 1,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: { xs: "normal", sm: "nowrap" },
            overflowWrap: "anywhere",
          }}
        >
          {label}
        </Typography>
      </CustomTooltip>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        {chip ? (
          <Chip
            label={resolvedValue}
            size="small"
            color={chipColor || "default"}
            variant="outlined"
            sx={(theme) => ({
              [theme.breakpoints.down("sm")]: {
                height: "auto",
                "& .MuiChip-label": {
                  py: 0.5,
                  whiteSpace: "normal",
                  overflowWrap: "anywhere",
                },
              },
            })}
          />
        ) : isJsonValue ? (
          <ExpandableJson value={resolvedValue} />
        ) : (
          <Typography
            variant="body2"
            sx={{
              fontSize: "11px",
              color: color || "text.primary",
              fontFamily: mono ? "monospace" : "inherit",
              wordBreak: "break-word",
            }}
          >
            {dateTime ? (
              <Box component="time" dateTime={dateTime}>
                {resolvedValue}
              </Box>
            ) : (
              resolvedValue
            )}
          </Typography>
        )}
      </Box>
      {copyable && (
        <Tooltip title={`Copy ${label}`}>
          <IconButton
            size="small"
            aria-label={`Copy ${label}`}
            onClick={async () => {
              if (await copyToClipboard(value)) {
                enqueueSnackbar(`${label} copied`, {
                  variant: "info",
                  autoHideDuration: 1500,
                });
              }
            }}
            sx={{ ml: 0.5, p: 0.25, flexShrink: 0 }}
          >
            <Iconify
              icon="solar:copy-linear"
              width={11}
              sx={{ color: "text.secondary" }}
            />
          </IconButton>
        </Tooltip>
      )}
    </Box>
  );
};

DetailRow.propTypes = {
  label: PropTypes.string.isRequired,
  dateTime: PropTypes.string,
  // eslint-disable-next-line react/forbid-prop-types
  value: PropTypes.any,
  color: PropTypes.string,
  chip: PropTypes.bool,
  chipColor: PropTypes.string,
  mono: PropTypes.bool,
  copyable: PropTypes.bool,
};

// ── Error details — structured display for failed eval rows ──
// Uses the same `classifyTaskError` helper as the Logs tab so error
// rows in the side drawer get the same actionable formatting:
//   - Strip the redundant "Error during evaluation:" prefix
//   - Show a friendly title (e.g. "Missing attribute on spans")
//   - Show the normalized message in a monospace block
//   - List the actionable hints from the classifier
//   - Keep the full raw error in a collapsed details for support copy-paste
const ErrorDetails = ({ rawError }) => {
  const [showRaw, setShowRaw] = useState(false);
  const classified = useMemo(
    () => classifyTaskError(rawError || ""),
    [rawError],
  );
  if (!rawError) return null;

  return (
    <Box sx={{ mt: 1.5 }}>
      <Typography
        variant="caption"
        fontWeight={600}
        color="error.main"
        sx={{ mb: 1, display: "block" }}
      >
        Error
      </Typography>

      {/* Title row — icon + classified title */}
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 1,
          p: 1.25,
          borderRadius: "6px",
          border: "1px solid",
          borderColor: "status.danger.border",
          bgcolor: "status.danger.bg",
        }}
      >
        <Box
          sx={(t) => ({
            width: 28,
            height: 28,
            borderRadius: "6px",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            bgcolor: alpha(t.palette.error.main, 0.15),
            flexShrink: 0,
          })}
        >
          <Iconify
            icon={classified.icon}
            width={14}
            sx={{ color: "error.main" }}
          />
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography
            variant="subtitle2"
            fontWeight={600}
            sx={{ fontSize: "11px", lineHeight: 1.4, mb: 0.25 }}
          >
            {classified.title}
          </Typography>
          <Typography
            variant="body2"
            sx={{
              fontSize: "11px",
              fontFamily: "monospace",
              color: "text.secondary",
              wordBreak: "break-word",
              lineHeight: 1.5,
            }}
          >
            {classified.normalized}
          </Typography>
        </Box>
      </Box>

      {/* Actionable hints */}
      {classified.hints?.length > 0 && (
        <Box sx={{ mt: 1.25 }}>
          <Typography
            variant="caption"
            fontWeight={600}
            sx={{
              display: "block",
              fontSize: "11px",
              textTransform: "none",
              letterSpacing: "0.5px",
              color: "text.disabled",
              mb: 0.5,
            }}
          >
            How to fix
          </Typography>
          <Box
            component="ul"
            sx={{
              m: 0,
              pl: 2,
              display: "flex",
              flexDirection: "column",
              gap: 0.5,
            }}
          >
            {classified.hints.map((hint, i) => (
              <Typography
                // eslint-disable-next-line react/no-array-index-key
                key={i}
                component="li"
                variant="body2"
                sx={{
                  fontSize: "11px",
                  lineHeight: 1.5,
                  color: "text.secondary",
                }}
              >
                {hint}
              </Typography>
            ))}
          </Box>
        </Box>
      )}

      {/* Raw error — collapsed by default, available for support context */}
      <Box sx={{ mt: 1.25 }}>
        <ButtonBase
          disableRipple
          onClick={() => setShowRaw((v) => !v)}
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            border: "none",
            background: "transparent",
            color: "text.disabled",
            fontSize: "11px",
            textTransform: "none",
            letterSpacing: "0.5px",
            fontWeight: 600,
            cursor: "pointer",
            p: 0,
            "&:hover": { color: "text.secondary" },
          }}
        >
          <Iconify
            icon={
              showRaw
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={11}
          />
          Raw error
        </ButtonBase>
        {showRaw && (
          <Box
            sx={(t) => ({
              mt: 0.5,
              p: 1,
              borderRadius: "4px",
              bgcolor: alpha(t.palette.error.main, 0.06),
              border: "1px solid",
              borderColor: alpha(t.palette.error.main, 0.15),
            })}
          >
            <Typography
              sx={{
                fontSize: "11px",
                fontFamily: "monospace",
                color: "text.secondary",
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                lineHeight: 1.5,
              }}
            >
              {rawError}
            </Typography>
          </Box>
        )}
      </Box>
    </Box>
  );
};

ErrorDetails.propTypes = {
  rawError: PropTypes.string,
};

PartialInputWarningDetails.propTypes = {
  warnings: PropTypes.arrayOf(PropTypes.object),
};

// ── Detail panel content (Formatted / JSON toggle) ──
const DetailPanelContent = ({ row, isDark, onOpenTrace }) => {
  const [viewMode, setViewMode] = useState("formatted");
  const runDate = toValidDate(row.created_at);
  const detail = row.detail || {};
  const warnings = row.warnings || detail.warnings || [];
  const json = useMemo(() => JSON.stringify(detail, null, 2), [detail]);
  const parsedResult = parsePythonReprIfNeeded(row.result);
  const resultScore =
    parsedResult &&
    typeof parsedResult === "object" &&
    !Array.isArray(parsedResult)
      ? parsedResult.score
      : null;
  const effectiveScore = row.score ?? resultScore ?? null;
  return (
    <Box
      sx={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}
    >
      {/* Tab toggle */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          px: 1.5,
          py: 0.75,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
          gap: 0.5,
        }}
      >
        <Box
          role="group"
          aria-label="Run detail view"
          sx={{ display: "flex", alignItems: "center", gap: 0.5 }}
        >
          {["formatted", "json"].map((m) => (
            <ButtonBase
              key={m}
              disableRipple
              aria-pressed={viewMode === m}
              onClick={() => setViewMode(m)}
              sx={{
                px: 1.5,
                py: 0.375,
                borderRadius: "6px",
                fontSize: "11px",
                fontWeight: viewMode === m ? 600 : 400,
                color: viewMode === m ? "text.primary" : "text.secondary",
                backgroundColor:
                  viewMode === m ? "action.hover" : "transparent",
                "&.Mui-focusVisible": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                  outlineOffset: 1,
                },
              }}
            >
              {m === "formatted" ? "Formatted" : "JSON"}
            </ButtonBase>
          ))}
        </Box>
        {onOpenTrace && (
          <Button
            size="small"
            variant="outlined"
            startIcon={<Iconify icon="solar:eye-linear" width={13} />}
            onClick={onOpenTrace}
            sx={{ ml: "auto" }}
          >
            Open trace
          </Button>
        )}
      </Box>

      {/* Scrollable content area. `pb: 6` keeps the last field above
          any floating chat/help widgets pinned to the viewport's
          bottom-right. */}
      <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", pb: 6 }}>
        {viewMode === "json" ? (
          <Box sx={{ height: 360 }}>
            <Editor
              key={row.id}
              height="100%"
              language="json"
              value={json}
              theme={isDark ? "vs-dark" : "vs"}
              options={{
                readOnly: true,
                minimap: { enabled: false },
                fontSize: 11,
                fontFamily: "'Fira Code', Menlo, monospace",
                lineNumbers: "on",
                scrollBeyondLastLine: false,
                automaticLayout: true,
                wordWrap: "on",
                folding: true,
                padding: { top: 8 },
                renderLineHighlight: "none",
                domReadOnly: true,
              }}
            />
          </Box>
        ) : (
          <Box sx={{ px: 1.5, py: 1 }}>
            <Box sx={{ display: "flex", flexDirection: "column", gap: 0 }}>
              <DetailRow
                label="Score"
                value={
                  effectiveScore != null
                    ? typeof effectiveScore === "number"
                      ? effectiveScore.toFixed(2)
                      : String(effectiveScore)
                    : "—"
                }
                color={
                  typeof effectiveScore === "number"
                    ? effectiveScore >= 0.7
                      ? "success.main"
                      : effectiveScore >= 0.3
                        ? "warning.main"
                        : "error.main"
                    : undefined
                }
              />
              {row.result && (
                <DetailRow
                  label="Result"
                  value={row.result}
                  chip
                  chipColor={
                    row.result === "Passed" || row.result === "Pass"
                      ? "success"
                      : row.result === "Failed" ||
                          row.result === "Fail" ||
                          row.result === "Error"
                        ? "error"
                        : "default"
                  }
                />
              )}
              <DetailRow
                label="Status"
                value={row.status || "—"}
                chip
                chipColor={
                  row.status === "success"
                    ? "success"
                    : row.status === "error"
                      ? "error"
                      : "default"
                }
              />
              <PartialInputWarningDetails warnings={warnings} />
              {detail.detail_complete === false && (
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ display: "block", py: 0.75, fontSize: "11px" }}
                >
                  Some large fields are not shown here.
                  {onOpenTrace && " Open the trace to see the full span."}
                </Typography>
              )}
              {detail.eval_name && (
                <DetailRow label="Eval" value={detail.eval_name} />
              )}
              {detail.model && (
                <DetailRow
                  label="Model"
                  value={
                    detail.ran_on_label
                      ? `Chosen: ${detail.model}`
                      : detail.model
                  }
                  mono
                />
              )}
              {detail.ran_on_label && (
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ display: "block", py: 0.75, fontSize: "11px" }}
                >
                  {`Ran on ${detail.ran_on_label}`}
                </Typography>
              )}

              {detail.target_type === "session" ? (
                <>
                  {detail.session_name && (
                    <DetailRow
                      label="Session"
                      value={detail.session_name}
                      mono
                    />
                  )}
                  {detail.session_id && (
                    <DetailRow
                      label="Session ID"
                      value={detail.session_id}
                      mono
                      copyable
                    />
                  )}
                </>
              ) : (
                <>
                  {detail.target_type === "trace" && (
                    <DetailRow
                      label="Type"
                      value="Trace eval"
                      chip
                      chipColor="info"
                    />
                  )}
                  {detail.span_name && (
                    <DetailRow label="Span" value={detail.span_name} mono />
                  )}
                  {detail.span_id && (
                    <DetailRow
                      label="Span ID"
                      value={detail.span_id}
                      mono
                      copyable
                    />
                  )}
                  {detail.trace_id && (
                    <DetailRow
                      label="Trace ID"
                      value={detail.trace_id}
                      mono
                      copyable
                    />
                  )}
                </>
              )}
              {runDate && (
                <DetailRow
                  label="Ran at"
                  value={formatTraceTimestamp(runDate)}
                  dateTime={runDate.toISOString()}
                />
              )}

              {/* Input Variables — the eval mapping resolved against
                  this span. Each variable's value can be a string,
                  number, dict, or list. DetailRow auto-switches to
                  JsonValueTree for non-primitive values so users can
                  drill into nested keys (e.g. `prompt.messages.0.content`)
                  instead of seeing `[object Object]`. */}
              {detail.input_variables &&
                typeof detail.input_variables === "object" &&
                Object.keys(detail.input_variables).length > 0 && (
                  <>
                    <Typography
                      variant="caption"
                      fontWeight={600}
                      sx={{
                        mt: 1.5,
                        mb: 0.5,
                        display: "block",
                        fontSize: "11px",
                        textTransform: "none",
                        letterSpacing: "0.5px",
                        color: "text.disabled",
                      }}
                    >
                      Input Variables
                    </Typography>
                    {Object.entries(detail.input_variables).map(
                      ([varName, varValue]) => (
                        <DetailRow
                          key={varName}
                          label={varName}
                          value={varValue}
                          mono
                        />
                      ),
                    )}
                  </>
                )}

              {/* Error rows get a structured ErrorDetails block (icon
                  + classified title + actionable hints + raw collapsed).
                  Successful rows get the eval's reasoning as a plain
                  Explanation block. We pick whichever raw string is
                  available — `error_message` is set on errors,
                  `reason` is set on both. */}
              {row.status === "error" ? (
                <ErrorDetails rawError={detail.error_message || row.reason} />
              ) : (
                row.reason && (
                  <>
                    <Typography
                      variant="caption"
                      fontWeight={600}
                      sx={{ mt: 1.5, mb: 0.5 }}
                    >
                      Explanation
                    </Typography>
                    <Box
                      sx={{
                        fontSize: "11px",
                        color: "text.secondary",
                        lineHeight: 1.6,
                      }}
                    >
                      <CellMarkdown spacing={0} text={row.reason} />
                    </Box>
                  </>
                )
              )}
            </Box>
          </Box>
        )}
      </Box>
    </Box>
  );
};

// Usage runs completed without an execution error, regardless of verdict.
const NO_COMPLETED_RUNS_MESSAGE = "No completed evaluation runs in this period";

const PRESET_PERIOD_MS = {
  "30m": 30 * 60 * 1000,
  "1h": 60 * 60 * 1000,
  "6h": 6 * 60 * 60 * 1000,
  "1d": 24 * 60 * 60 * 1000,
  "7d": 7 * 24 * 60 * 60 * 1000,
  "30d": 30 * 24 * 60 * 60 * 1000,
  "90d": 90 * 24 * 60 * 60 * 1000,
  "180d": 180 * 24 * 60 * 60 * 1000,
  "365d": 365 * 24 * 60 * 60 * 1000,
};

// ── Main ──
const TaskUsageTab = ({ taskId, projectId, onViewLogs }) => {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const isPhone = useMediaQuery(theme.breakpoints.down("sm"));

  const [dateOption, setDateOption] = useState(DATE_OPTION.THIRTY_DAYS);
  const [dateFilter, setDateFilter] = useState(null);
  const [pinnedPresetRange, setPinnedPresetRange] = useState(null);
  const [page, setPage] = useState(0);
  // Default to 50 per page — tasks typically have many runs and 25 felt
  // too narrow once users started exploring all-time data.
  const [pageSize, setPageSize] = useState(50);
  // The open run is tracked by id, not position: runs are newest-first, so in
  // a continuous task a refetch shifts every row down as new runs arrive.
  // Changing the date range, page or eval filter swaps the list entirely, so
  // those close the run panel and trace drawer.
  const [detailRunId, setDetailRunId] = useState(null);
  // The trace drawer always shows the selected run's trace, so closing it
  // lands back on the run panel for whichever run it was showing.
  const [traceDrawerOpen, setTraceDrawerOpen] = useState(false);
  const [evalIdFilter, setEvalIdFilter] = useState("all");

  const period = DATE_OPTION_TO_PERIOD[dateOption] || DEFAULT_USAGE_PERIOD;
  const apiEvalId = evalIdFilter === "all" ? undefined : evalIdFilter;
  // DateTimeRangePicker already supplies an exclusive end, including for Custom.
  const explicitDateRange = [
    DATE_OPTION.CUSTOM,
    DATE_OPTION.TODAY,
    DATE_OPTION.YESTERDAY,
  ].includes(dateOption)
    ? dateFilter
    : undefined;

  const {
    data: chartData,
    isLoading: chartLoading,
    isError: chartError,
    refetch: retryChart,
  } = useTaskUsageChart(taskId, {
    period,
    evalId: apiEvalId,
    dateRange: explicitDateRange,
  });
  const logsDateRange =
    explicitDateRange || (page > 0 ? pinnedPresetRange : undefined);
  const {
    data: logsData,
    isLoading: logsLoading,
    isFetching: logsFetching,
    isError: logsError,
    refetch: retryLogs,
  } = useTaskUsageLogs(taskId, {
    page,
    pageSize,
    period,
    evalId: apiEvalId,
    dateRange: logsDateRange,
  });

  useEffect(() => {
    if (
      typeof logsData?.current_page === "number" &&
      logsData.current_page >= 1 &&
      logsData.current_page - 1 !== page
    ) {
      setPage(logsData.current_page - 1);
      if (logsData.current_page === 1) {
        setPinnedPresetRange(null);
      }
    }
  }, [logsData?.current_page, page]);

  const stats = chartData?.stats || {};
  const chart = chartData?.chart || [];
  const evalsList = chartData?.evals || [];
  const logItems = logsData?.results || [];
  const summaryIsSampled = !!stats.runs_period_is_lower_bound;
  const lowerBoundSuffix = summaryIsSampled ? "+" : "";
  // The table's read counts only up to the row after its page. The chart's
  // read of the same period and evaluation counted every run, unless sampled.
  const summaryHasTotal =
    !!logsData?.count_is_lower_bound &&
    !summaryIsSampled &&
    stats.runs_period >= logsData.count;
  const totalLogs = summaryHasTotal ? stats.runs_period : logsData?.count || 0;
  const logsCountIsLowerBound =
    !!logsData?.count_is_lower_bound && !summaryHasTotal;
  const hasMoreLogs = !!logsData?.has_more;
  const pageLimitReached = !!logsData?.page_limit_reached;
  // The server flags only its last allowed page, so the runs browsed up to
  // and including this page are everything the list can show.
  const browsedRunCount = (page + 1) * pageSize;
  const paginationTotal = pageLimitReached
    ? browsedRunCount
    : hasMoreLogs
      ? Math.max(totalLogs, (page + 1) * pageSize + 1)
      : totalLogs;

  // Pick the chart's output type. With the "all evals" filter we default
  // to pass_fail. With a specific eval selected, we use that eval's
  // output_type so the chart switches between pass-rate and avg-score.
  const chartOutputType = useMemo(() => {
    if (evalIdFilter === "all") {
      // If every configured eval is the same type, use it; otherwise default
      // to pass_fail (most common).
      const types = new Set(evalsList.map((e) => e.output_type));
      if (types.size === 1) return [...types][0];
      return "pass_fail";
    }
    const sel = evalsList.find((e) => e.id === evalIdFilter);
    return sel?.output_type || "pass_fail";
  }, [evalIdFilter, evalsList]);

  // Logs are server-side paginated. The eval-usage tab has a client-side
  // search box but it's misleading on a paginated table — users would
  // search "X" expecting all-task results but only see matches on the
  // current page. We omit it here; if a search is needed, it should be
  // wired through to the backend as a query param.
  const visibleLogs = logItems;

  const desktopColumns = useDesktopColumns();
  const handleRowClick = useCallback((row) => setDetailRunId(row.id), []);
  const columns = useMemo(
    () =>
      isPhone
        ? [
            {
              id: "eval_name",
              header: "Evaluation",
              meta: { flex: 1 },
              enableSorting: false,
              cell: ({ row, tabIndex }) => (
                <CompactRun
                  run={row.original}
                  tabIndex={tabIndex}
                  onClick={handleRowClick}
                />
              ),
            },
          ]
        : desktopColumns,
    [desktopColumns, handleRowClick, isPhone],
  );
  const showRunAt = useCallback(
    (index) => setDetailRunId(visibleLogs[index]?.id ?? null),
    [visibleLogs],
  );

  const foundDetailIndex =
    detailRunId === null
      ? -1
      : visibleLogs.findIndex((l) => l.id === detailRunId);
  // The open run dropped off this page (enough newer runs pushed it past the
  // page size): close the panel rather than reopen it if it scrolls back.
  if (detailRunId !== null && foundDetailIndex === -1) setDetailRunId(null);
  const detailIndex = foundDetailIndex === -1 ? null : foundDetailIndex;
  const detailRow = detailIndex !== null ? visibleLogs[detailIndex] : null;
  const detailTraceId = getRunTraceId(detailRow);
  // Landing on a run without a trace (a session-level row, or the row going
  // away on refetch) ends the trace view, so a later run with a trace doesn't
  // reopen the drawer unasked.
  if (traceDrawerOpen && !detailTraceId) setTraceDrawerOpen(false);
  const isTraceDrawerShown = traceDrawerOpen && !!projectId && !!detailTraceId;
  const prevTraceRunIndex =
    detailIndex !== null
      ? findAdjacentTraceRunIndex(visibleLogs, detailIndex, -1)
      : -1;
  const nextTraceRunIndex =
    detailIndex !== null
      ? findAdjacentTraceRunIndex(visibleLogs, detailIndex, 1)
      : -1;

  const closeDetail = useCallback(() => {
    setDetailRunId(null);
    setTraceDrawerOpen(false);
  }, []);

  // Keyboard shortcuts: j/k for next/prev, Esc to close — same as eval usage
  useEffect(() => {
    if (detailIndex === null) return undefined;
    const handler = (e) => {
      if (e.repeat) return;
      if (isEditableElement(e)) return;
      // The trace drawer handles j/k/Esc itself (on `document`, so before
      // this `window` listener): skip keys it handled. While it is open it
      // owns the keyboard, j/k at either end of the run list included. The
      // voice call drawer has no Esc of its own, so Esc closes it here.
      if (e.defaultPrevented) return;
      if (isTraceDrawerShown) {
        if (e.key === "Escape") setTraceDrawerOpen(false);
        return;
      }
      if (e.key === "k") {
        e.preventDefault();
        showRunAt(Math.max(0, detailIndex - 1));
      } else if (e.key === "j") {
        e.preventDefault();
        showRunAt(Math.min(visibleLogs.length - 1, detailIndex + 1));
      } else if (e.key === "Escape") {
        closeDetail();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [
    detailIndex,
    visibleLogs.length,
    isTraceDrawerShown,
    closeDetail,
    showRunAt,
  ]);

  return (
    // `position: relative` so the absolutely-positioned detail panel
    // (below) anchors against this container instead of the document.
    <Box
      sx={{
        display: "flex",
        height: "100%",
        minHeight: 0,
        position: "relative",
      }}
    >
      {/* ── Main content ── */}
      <Box
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          minHeight: 0,
          minWidth: 0,
          // On a phone the chart leaves little room under it, so the tab
          // scrolls down to a runs grid of usable height.
          overflowY: { xs: "auto", sm: "visible" },
          p: 2,
          transition: "margin-right 0.2s",
        }}
      >
        {/* Date picker + eval filter + stats */}
        <Box
          sx={{
            flexShrink: 0,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            pb: 1.5,
            gap: 2,
            flexWrap: "wrap",
          }}
        >
          {/* Capped at the line's width and free to shrink below the chips'
              total width, so on a phone the picker's own strip scrolls
              sideways instead of running past the screen. A chip reached
              with Tab is scrolled fully into that strip, not left cut off
              at its edge. */}
          <Box
            onFocusCapture={(e) => {
              if (e.currentTarget.contains(e.target)) {
                e.target.scrollIntoView?.({
                  block: "nearest",
                  inline: "nearest",
                });
              }
            }}
            sx={(t) => ({
              display: "flex",
              alignItems: "center",
              gap: 1,
              flexShrink: 0,
              flexWrap: { xs: "wrap", sm: "nowrap" },
              minWidth: 0,
              maxWidth: "100%",
              [t.breakpoints.down("sm")]: {
                // The shared picker is a scroll container around a fixed-height
                // preset strip. Let that strip reflow here without shrinking chips.
                "& > .MuiBox-root > .MuiBox-root": {
                  flexWrap: "wrap",
                  minWidth: 0,
                  width: "100%",
                  height: "auto",
                  border: 0,
                  gap: 0.5,
                  "& > .MuiButton-root": {
                    flexShrink: 0,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: "4px",
                  },
                },
              },
            })}
          >
            <DateTimeRangePicker
              includeOneHour
              dateOption={dateOption}
              setDateOption={(opt) => {
                setDateOption(opt);
                setPinnedPresetRange(null);
                setPage(0);
                closeDetail();
              }}
              setParentDateFilter={(range) => {
                // The custom range feeds the API query, so editing it while on
                // page N can land past the end of the new result set.
                setDateFilter(range);
                setPinnedPresetRange(null);
                setPage(0);
                closeDetail();
              }}
              dateFilter={dateFilter}
            />
            {/* Eval filter — only show when the task has >1 configured eval */}
            {evalsList.length > 1 && (
              <Select
                value={evalIdFilter}
                onChange={(e) => {
                  setEvalIdFilter(e.target.value);
                  setPinnedPresetRange(null);
                  setPage(0);
                  closeDetail();
                }}
                size="small"
                sx={{
                  fontSize: "11px",
                  height: 32,
                  minWidth: 180,
                }}
              >
                <MenuItem value="all">All evaluations</MenuItem>
                {evalsList.map((ev) => (
                  <MenuItem key={ev.id} value={ev.id}>
                    {ev.name}
                  </MenuItem>
                ))}
              </Select>
            )}
          </Box>
          {!chartLoading && !chartError && (
            <Box
              sx={{
                display: "flex",
                gap: 2,
                alignItems: "center",
                flexShrink: 0,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "6px",
                px: 1.5,
                py: 0.5,
              }}
            >
              <StatPill
                label="Completed runs"
                value={`${stats.runs_period ?? 0}${lowerBoundSuffix}`}
              />
            </Box>
          )}
        </Box>

        {/* Chart */}
        <Box
          sx={{
            flexShrink: 0,
            height: 180,
            borderRadius: "8px",
            border: "1px solid",
            borderColor: "divider",
            p: 1.5,
            mb: 1.5,
            backgroundColor: "background.default",
          }}
        >
          {chartLoading ? (
            <Skeleton variant="rounded" width="100%" height="100%" />
          ) : chartError ? (
            <Box
              role="alert"
              sx={{
                display: "flex",
                flexDirection: "column",
                justifyContent: "center",
                alignItems: "center",
                gap: 1,
                height: "100%",
              }}
            >
              <Typography variant="caption" color="warning.main">
                {QUERY_FAILED_RETRY_MESSAGE}
              </Typography>
              <Button size="small" onClick={() => retryChart()}>
                Retry
              </Button>
            </Box>
          ) : chart.length > 0 ? (
            <UsageChart data={chart} outputType={chartOutputType} />
          ) : (
            <Box
              sx={{
                display: "flex",
                justifyContent: "center",
                alignItems: "center",
                height: "100%",
              }}
            >
              <Typography variant="caption" color="text.disabled">
                {NO_COMPLETED_RUNS_MESSAGE}
              </Typography>
            </Box>
          )}
        </Box>

        {/* Logs table */}
        <Box
          sx={{
            flex: { xs: "1 0 auto", sm: 1 },
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
          }}
        >
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              mb: 1,
              flexShrink: 0,
            }}
          >
            <Typography variant="body2" fontWeight={600}>
              Completed evaluation runs
              {logsFetching && (
                <Typography
                  component="span"
                  variant="caption"
                  color="text.disabled"
                  sx={{ ml: 1 }}
                >
                  Updating...
                </Typography>
              )}
            </Typography>
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              {pageLimitReached && (
                <Typography
                  variant="caption"
                  color="warning.main"
                  sx={{ fontSize: "11px" }}
                >
                  Showing the most recent {browsedRunCount.toLocaleString()}{" "}
                  runs. Narrow the date range or pick one evaluation to see
                  older runs.
                </Typography>
              )}
              {totalLogs > 0 && (
                <Typography
                  variant="caption"
                  color="text.disabled"
                  sx={{ fontSize: "11px" }}
                >
                  {totalLogs.toLocaleString()}
                  {logsCountIsLowerBound ? "+" : ""} total run
                  {totalLogs !== 1 ? "s" : ""}
                </Typography>
              )}
            </Box>
          </Box>
          {/* `display: flex` is required here so the inner DataTable Box
              (which itself uses `flex: 1`) actually inherits a bounded
              height. Without it the DataGrid renders every row at
              natural height and the table grows past the viewport,
              hiding the pagination footer and breaking internal scroll. */}
          <Box
            sx={{
              // On a phone the grid keeps its own scroller at the height of a
              // header row plus several compact runs (about nine when the
              // screen has room), instead of being squeezed under the chart.
              flex: { xs: "1 0 360px", sm: 1 },
              minHeight: { xs: 360, sm: 0 },
              minWidth: 0,
              display: "flex",
            }}
          >
            <DataTable
              columns={columns}
              rowHeight={isPhone ? 80 : undefined}
              data={visibleLogs}
              isLoading={logsLoading && !logsData}
              rowCount={totalLogs}
              onRowClick={handleRowClick}
              activeRowId={detailRow?.id}
              emptyMessage={
                logsError
                  ? QUERY_FAILED_RETRY_MESSAGE
                  : NO_COMPLETED_RUNS_MESSAGE
              }
              // A failed read keeps the plain retry message above.
              emptyContent={
                logsError ? undefined : (
                  <EmptyContent
                    title={NO_COMPLETED_RUNS_MESSAGE}
                    description="Runs that ended in an error are in the Logs tab."
                    action={
                      onViewLogs ? (
                        <Button
                          size="small"
                          variant="outlined"
                          onClick={onViewLogs}
                        >
                          View logs
                        </Button>
                      ) : undefined
                    }
                  />
                )
              }
            />
          </Box>
          {logsError && (
            <Box
              role="alert"
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                color: "warning.main",
                fontSize: 11,
                py: 0.5,
              }}
            >
              {QUERY_FAILED_RETRY_MESSAGE}
              <Button
                size="small"
                onClick={() => {
                  if (page > 0) {
                    setPinnedPresetRange(null);
                    setPage(0);
                    closeDetail();
                  } else {
                    retryLogs();
                  }
                }}
              >
                Retry
              </Button>
            </Box>
          )}
          <Box sx={{ flexShrink: 0 }}>
            <DataTablePagination
              page={page}
              pageSize={pageSize}
              total={paginationTotal}
              onPageChange={(p) => {
                if (p === 0) {
                  setPinnedPresetRange(null);
                } else if (!explicitDateRange && !pinnedPresetRange) {
                  const newestTs = Date.parse(
                    logsData?.results?.[0]?.created_at || "",
                  );
                  const endMs = Number.isFinite(newestTs)
                    ? newestTs + 1
                    : Date.now();
                  const spanMs =
                    PRESET_PERIOD_MS[period] || PRESET_PERIOD_MS["30d"];
                  setPinnedPresetRange([
                    new Date(endMs - spanMs).toISOString(),
                    new Date(endMs).toISOString(),
                  ]);
                }
                setPage(p);
                closeDetail();
              }}
              onPageSizeChange={(s) => {
                setPageSize(s);
                setPinnedPresetRange(null);
                setPage(0);
                closeDetail();
              }}
              pageSizeOptions={[25, 50, 100]}
            />
          </Box>
        </Box>
      </Box>

      {/* ── Side panel (non-modal overlay) ──
          Anchored to the right edge of the parent (which has
          `position: relative`). Positioning is `absolute` rather than
          inline-flex because:
          1. The flex-sibling layout was producing a chain of nested
             `flex: 1` containers that occasionally lost their constraint
             — content past "Span ID" was clipped without scroll.
          2. Absolute positioning gives the panel its own stacking
             context with a high `zIndex`, so floating chat widgets
             floating widgets don't overlap the content.
          3. The table on the left stays full-width when the panel
             opens — no squished columns. */}
      <Slide
        direction="left"
        in={detailIndex !== null}
        mountOnEnter
        unmountOnExit
      >
        <Box
          sx={{
            position: "absolute",
            top: 0,
            right: 0,
            bottom: 0,
            width: 480,
            maxWidth: "100%",
            boxSizing: "border-box",
            zIndex: 10,
            borderLeft: "1px solid",
            borderColor: "divider",
            display: "flex",
            flexDirection: "column",
            backgroundColor: "background.paper",
            // Soft shadow on the left edge so the panel visually
            // separates from the table behind it.
            boxShadow: (t) =>
              t.palette.mode === "dark"
                ? "-8px 0 24px rgba(0,0,0,0.4)"
                : "-8px 0 24px rgba(0,0,0,0.08)",
          }}
        >
          {/* Header with prev/next */}
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              px: 1.5,
              py: 1,
              borderBottom: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
              <Tooltip title="Previous (k)">
                <span>
                  <IconButton
                    aria-label="Previous run"
                    aria-keyshortcuts="k"
                    size="small"
                    disabled={detailIndex === 0}
                    onClick={() => showRunAt(detailIndex - 1)}
                  >
                    <Iconify icon="solar:arrow-up-linear" width={14} />
                  </IconButton>
                </span>
              </Tooltip>
              <Tooltip title="Next (j)">
                <span>
                  <IconButton
                    aria-label="Next run"
                    aria-keyshortcuts="j"
                    size="small"
                    disabled={detailIndex >= visibleLogs.length - 1}
                    onClick={() => showRunAt(detailIndex + 1)}
                  >
                    <Iconify icon="solar:arrow-down-linear" width={14} />
                  </IconButton>
                </span>
              </Tooltip>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ ml: 0.5 }}
              >
                {detailIndex !== null
                  ? `${detailIndex + 1} / ${visibleLogs.length}`
                  : ""}
              </Typography>
              <Box sx={{ display: "flex", gap: 0.25, ml: 0.5 }}>
                <Box
                  sx={{
                    px: 0.5,
                    py: 0.125,
                    borderRadius: "4px",
                    fontSize: "11px",
                    fontFamily: "monospace",
                    border: "1px solid",
                    borderColor: "divider",
                    color: "text.disabled",
                    lineHeight: 1.4,
                  }}
                >
                  k
                </Box>
                <Box
                  sx={{
                    px: 0.5,
                    py: 0.125,
                    borderRadius: "4px",
                    fontSize: "11px",
                    fontFamily: "monospace",
                    border: "1px solid",
                    borderColor: "divider",
                    color: "text.disabled",
                    lineHeight: 1.4,
                  }}
                >
                  j
                </Box>
              </Box>
            </Box>
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              {detailRow && (
                <Typography
                  variant="caption"
                  color="text.disabled"
                  sx={{ fontFamily: "monospace", fontSize: "11px" }}
                >
                  {detailRow.id?.slice(0, 12)}
                </Typography>
              )}
              <Tooltip title="Close (Esc)">
                <IconButton
                  aria-label="Close run details"
                  aria-keyshortcuts="Escape"
                  size="small"
                  onClick={closeDetail}
                >
                  <Iconify icon="solar:close-linear" width={14} />
                </IconButton>
              </Tooltip>
            </Box>
          </Box>
          {detailRow && (
            <DetailPanelContent
              row={detailRow}
              isDark={isDark}
              onOpenTrace={
                projectId && detailTraceId
                  ? () => setTraceDrawerOpen(true)
                  : undefined
              }
            />
          )}
        </Box>
      </Slide>

      {/* Mounted only while open: each Open trace starts fresh on the
          evaluated span, not on whichever span was clicked last time. */}
      {isTraceDrawerShown && (
        <TaskRunTraceDrawer
          open
          onClose={() => setTraceDrawerOpen(false)}
          projectId={projectId}
          traceId={detailTraceId}
          spanId={getRunSpanId(detailRow)}
          onPrev={() => showRunAt(prevTraceRunIndex)}
          onNext={() => showRunAt(nextTraceRunIndex)}
          hasPrev={prevTraceRunIndex !== -1}
          hasNext={nextTraceRunIndex !== -1}
        />
      )}
    </Box>
  );
};

TaskUsageTab.propTypes = {
  taskId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  // Switches the task page to its Logs tab, where failed runs are listed.
  onViewLogs: PropTypes.func,
};

export default TaskUsageTab;
