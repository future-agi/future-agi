import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Chip, Typography } from "@mui/material";
import { alpha } from "@mui/material/styles";
import Markdown from "src/utils/safe-markdown";
import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { enqueueSnackbar } from "notistack";
import EvalErrorLocalization from "./EvalErrorLocalization";
import EvalStatusIndicator from "src/components/eval/EvalStatusIndicator";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { EVAL_STATUS, getEvalNonScoreStatus } from "src/utils/evalStatus";
import { evalVerdict } from "./evalVerdict";
import EvalRequirementBadge from "./EvalRequirementBadge";

// Kept locally so callers that don't supply an onFixWithFalcon handler still
// see the informational toast — preserves pre-integration behavior.
function defaultFixNotice() {
  enqueueSnackbar("Fix with AI isn’t available in this view", {
    variant: "info",
  });
}

/**
 * Shared evals tab view — the visual presentation originally lived inside
 * src/components/traceDetail/SpanDetailPane.jsx as EvalsTabContent. It was
 * extracted here so both the trace detail drawer and the voice drawer can
 * render identical eval tables.
 *
 * The component is data-shape agnostic: callers pass a pre-normalized list
 * of eval rows matching the `EvalRow` shape below. Use
 * `collectAllEvalsFromEntry` for the trace drawer's span-subtree case, or
 * map your own data into the canonical shape for other drawers.
 */

/**
 * EvalRow shape (each item in the `evals` prop):
 * {
 *   id:           string (unique, used as React key)
 *   eval_name:    string — primary display name
 *   score:        number 0-100 | null — drives the colored badge
 *   score_label?: string — optional override for the score cell (e.g. "Pass")
 *   explanation?: string — markdown explanation, expands inline
 *   spanName?:    string — optional span context
 *   spanId?:      string — optional, enables "View span" action
 * }
 */

/**
 * Walk a trace entry subtree and flatten all eval_scores into a flat list.
 * Keeps the trace drawer's existing behavior — exported so SpanDetailPane
 * can continue using it without duplication.
 */
export function collectAllEvalsFromEntry(entry) {
  const rows = [];
  function walk(e, spanId) {
    const s = e?.observation_span || {};
    const evals = e?.eval_scores || [];
    for (const ev of evals) {
      rows.push({
        // Spread the raw eval so error_analysis, cell_id, selected_input_key,
        // input_data, input_types, error_localizer_status flow through to
        // EvalTableRow → EvalErrorLocalization automatically.
        ...ev,
        id: `${s.id || spanId || "root"}-${ev.eval_config_id || ev.eval_name || rows.length}`,
        spanId: s.id || spanId,
        spanName: s.name || "unnamed",
        spanType: s.observation_type || "unknown",
        // Trace API writes "ERROR" into `result` instead of a dedicated error
        // field (voice API uses `error: true`). Unify both into `error` so the
        // shared EvalTableRow renderer only checks one signal.
        error: ev?.error === true || ev?.result === "ERROR",
      });
    }
    if (e?.children?.length) {
      for (const child of e.children) walk(child, null);
    }
  }
  walk(entry, null);
  return rows;
}

// `score >= 50` matches the summary's totalPass threshold. Some evals
// (label-based pass/fail) may come through with no numeric score — fall back
// to the textual label so we still hide Fix on those. Anything else (null
// score, arbitrary label) is treated as not-passed and keeps the button.
const isPassedEval = (ev) => {
  const verdict = evalVerdict(ev);
  if (verdict !== null) return verdict;
  const rawLabel = (ev?.score_label || "").trim();
  const numericLabel = parseFloat(rawLabel.replace(/%$/, ""));
  if (Number.isFinite(numericLabel)) return numericLabel >= 50;
  const label = rawLabel.toLowerCase();
  return label === "pass" || label === "passed" || label === "true";
};

/** Score (0-100) → status role: 80 and up passes, below 50 fails. */
function scoreRole(score) {
  if (score >= 80) return "success";
  if (score >= 50) return "warning";
  return "danger";
}

// Resizable columns. Until the user drags a header edge the table keeps its
// percentage layout; the first drag freezes every column at its rendered
// pixel width so only the dragged column changes. Widths persist per viewer.
const COL_MIN_WIDTH = { name: 80, score: 60, span: 80 };
const ACTION_COL_MIN_WIDTH = 90;
const CHEVRON_COL_WIDTH = 20;
const ROW_PADDING_X = 24;

const colWidthsStorageKey = (showSpanColumn) =>
  `evals-tab-col-widths:${showSpanColumn ? "span" : "nospan"}`;

function readColWidths(storageKey, columnKeys) {
  try {
    const stored = JSON.parse(localStorage.getItem(storageKey));
    return columnKeys.every((key) => Number.isFinite(stored?.[key]))
      ? stored
      : null;
  } catch {
    return null;
  }
}

function writeColWidths(storageKey, widths) {
  try {
    if (widths) localStorage.setItem(storageKey, JSON.stringify(widths));
    else localStorage.removeItem(storageKey);
  } catch {
    // Storage unavailable: the widths last for this view only.
  }
}

/** Per-column sx for the header and every row. */
function columnLayout(colWidths, showSpanColumn, showActions) {
  const percent = {
    name: showSpanColumn ? "30%" : "60%",
    score: showActions ? "15%" : "40%",
    span: "30%",
  };
  if (!colWidths) {
    return {
      row: {},
      name: { width: percent.name },
      score: { width: percent.score },
      span: { width: percent.span },
      action: { width: "25%", flexShrink: 0 },
    };
  }
  const fixed = (key) => ({ width: colWidths[key], flexShrink: 0 });
  const dataWidth =
    colWidths.name + colWidths.score + (showSpanColumn ? colWidths.span : 0);
  return {
    // Wider than the drawer scrolls horizontally instead of squeezing.
    row: {
      minWidth:
        CHEVRON_COL_WIDTH +
        dataWidth +
        (showActions ? ACTION_COL_MIN_WIDTH : 0) +
        ROW_PADDING_X,
    },
    name: fixed("name"),
    score: fixed("score"),
    span: fixed("span"),
    action: { flex: `1 0 ${ACTION_COL_MIN_WIDTH}px` },
  };
}

/** Single eval row with collapsible explanation + optional "View span" */
const EvalTableRow = ({
  ev,
  onSelectSpan,
  showSpanColumn,
  onFixWithFalcon,
  showFixWithFalcon,
  showErrorLocalization = true,
  layout,
}) => {
  const [expanded, setExpanded] = useState(false);
  const showActions = !!onSelectSpan;
  const isSkipped = ev?.skipped === true;
  const hasError = ev?.error === true && !isSkipped;
  // Every non-score state (queued / evaluating / skipped / errored) renders
  // through the shared EvalStatusIndicator so the drawer matches the tables:
  // Queued pill, full-cell Evaluating skeleton, Skipped chip, Error chip.
  const indicatorStatus = isSkipped
    ? EVAL_STATUS.SKIPPED
    : hasError
      ? EVAL_STATUS.ERRORED
      : getEvalNonScoreStatus(ev?.status);
  const evalName = ev.eval_name || ev.eval_config_id || "Eval";
  const explanation = ev.explanation || ev.eval_explanation;
  // Pass/Fail evals
  const isPassFail =
    ev.output_type === "pass_fail" || ev.output_type === "Pass/Fail";
  const passFailLabel =
    isPassFail && typeof ev.result === "boolean"
      ? ev.result
        ? "Pass"
        : "Fail"
      : null;

  const scoreLabel = isSkipped
    ? "Skipped"
    : hasError
      ? "Error"
      : ev.score_label ??
        passFailLabel ??
        (ev.score != null ? `${ev.score}%` : "—");

  // Error localization visibility — surfaced for every eval that has
  // enough identifiers to drive either the cell-based or trace-based
  // flow. Rows with just an explanation still expand without it.
  // Composite evals have no localizable input of their own — skip the whole
  // localization flow before computing any of its identifiers.
  const isComposite = ev?.template_type === "composite";
  const initialAnalysis = ev.error_analysis || ev.errorAnalysis || null;
  const cellId = ev.cell_id || ev.cellId;
  const observationSpanId =
    ev.observation_span_id || ev.observationSpanId || ev.spanId || ev.span_id;
  const customEvalConfigId =
    ev.custom_eval_config_id ||
    ev.customEvalConfigId ||
    ev.eval_config_id ||
    ev.evalConfigId;
  const projectVersionId =
    ev.project_version_id || ev.projectVersionId || ev.version_id;
  const initialStatus =
    ev.error_localizer_status || ev.errorLocalizerStatus || null;
  const hasErrorLocalization =
    showErrorLocalization &&
    !isComposite &&
    (ev?.error_localizer === true ||
      !!initialAnalysis ||
      !!cellId ||
      !!initialStatus ||
      !!(observationSpanId && customEvalConfigId));
  const canExpand = !!explanation || hasErrorLocalization;

  return (
    <>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          px: 1.5,
          py: 0.5,
          borderBottom: "1px solid",
          borderColor: "divider",
          "&:hover": { bgcolor: "action.hover" },
          minHeight: 32,
          ...layout.row,
        }}
      >
        {/* Expand chevron */}
        <Box
          onClick={() => canExpand && setExpanded((p) => !p)}
          sx={{
            width: 20,
            flexShrink: 0,
            cursor: canExpand ? "pointer" : "default",
          }}
        >
          {canExpand && (
            <Iconify
              icon={
                expanded
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={13}
              color="text.disabled"
            />
          )}
        </Box>

        {/* Eval name — widens to fill space when Span column is hidden */}
        <Box
          data-testid={`evals-col-name-${ev.id}`}
          onClick={() => canExpand && setExpanded((p) => !p)}
          sx={{
            ...layout.name,
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            minWidth: 0,
            cursor: canExpand ? "pointer" : "default",
          }}
        >
          <OverflowTooltip title={evalName}>
            <Typography noWrap sx={{ fontSize: 11, fontWeight: 500 }}>
              {evalName}
            </Typography>
          </OverflowTooltip>
          {!ev.removed && typeof ev.required === "boolean" && (
            <EvalRequirementBadge required={ev.required} />
          )}
          {ev.removed && (
            <Chip
              data-testid="removed-eval-marker"
              size="small"
              label="Removed"
              sx={{
                flexShrink: 0,
                bgcolor: "background.neutral",
                color: "text.subtitle",
              }}
            />
          )}
        </Box>

        {/* Score — non-score states (queued/evaluating/skipped/errored) show
            the shared indicator; choices render as plain text; pass/fail as a
            status badge; else the score */}
        <Box
          data-testid="eval-score-cell"
          sx={{
            ...layout.score,
            minHeight: 22,
            display: "flex",
            flexWrap: "wrap",
            gap: 0.5,
          }}
        >
          {indicatorStatus ? (
            <EvalStatusIndicator
              status={indicatorStatus}
              skippedReason={ev.skipped_reason}
            />
          ) : ev.score_items?.length ? (
            ev.score_items.map((item, i) => (
              <React.Fragment key={i}>
                <OverflowTooltip title={item}>
                  <Typography
                    noWrap
                    sx={{ typography: "s3", color: "text.primary" }}
                  >
                    {item}
                  </Typography>
                </OverflowTooltip>
                {i < ev.score_items.length - 1 && (
                  <Typography
                    component="span"
                    sx={{ typography: "s3", color: "text.disabled" }}
                  >
                    ·
                  </Typography>
                )}
              </React.Fragment>
            ))
          ) : passFailLabel != null ? (
            <StatusBadge
              role={ev.result ? "success" : "danger"}
              label={scoreLabel}
            />
          ) : ev.score != null ? (
            <StatusBadge
              role={scoreRole(ev.score)}
              label={scoreLabel}
              variant="badge"
              dot={false}
            />
          ) : typeof ev.passed === "boolean" ? (
            <StatusBadge
              role={ev.passed ? "success" : "danger"}
              label={scoreLabel}
              variant="badge"
              dot={false}
            />
          ) : (
            <Typography
              sx={{
                fontSize: 11,
                color: "text.primary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {scoreLabel}
            </Typography>
          )}
          {!indicatorStatus &&
            !isPassFail &&
            typeof ev.passThreshold === "number" &&
            Number.isFinite(ev.passThreshold) &&
            ev.passThreshold >= 0 &&
            ev.passThreshold <= 1 && (
              <Typography
                component="span"
                sx={{
                  typography: "s3",
                  color: "text.tertiary",
                  fontVariantNumeric: "tabular-nums",
                  whiteSpace: "nowrap",
                  alignSelf: "center",
                }}
              >
                {`pass ≥ ${Math.round(ev.passThreshold * 100)}%`}
              </Typography>
            )}
        </Box>

        {/* Span name — hidden for single-call views (voice drawer) */}
        {showSpanColumn && (
          <OverflowTooltip title={ev.spanName || ""}>
            <Typography
              noWrap
              sx={{ ...layout.span, fontSize: 11, color: "text.secondary" }}
            >
              {ev.spanName || ""}
            </Typography>
          </OverflowTooltip>
        )}

        {/* Action buttons — only where an eval can jump to its span */}
        {showActions && (
          <Box
            data-testid="eval-actions-column"
            sx={{
              ...layout.action,
              display: "flex",
              gap: 0.5,
              justifyContent: "flex-end",
            }}
          >
            {ev.spanId && (
              <Button
                size="small"
                variant="text"
                startIcon={<Iconify icon="solar:eye-linear" width={11} />}
                onClick={(e) => {
                  e.stopPropagation();
                  onSelectSpan(ev.spanId);
                }}
              >
                View span
              </Button>
            )}
          </Box>
        )}
      </Box>

      {/* Expanded area — markdown explanation + error localization +
          Fix with AI. Renders whenever any of those pieces exist. */}
      {expanded && canExpand && (
        <Box
          sx={{
            px: 1.5,
            pl: 4.5,
            py: 0.75,
            bgcolor: "background.default",
            borderBottom: "1px solid",
            borderColor: "divider",
            display: "flex",
            flexDirection: "column",
            gap: 1,
          }}
        >
          {explanation && (
            <Box
              sx={{
                fontSize: 11,
                color: "text.secondary",
                lineHeight: 1.6,
                "& p": { m: 0, mb: 0.5 },
                "& ul, & ol": { m: 0, pl: 2 },
                "& li": { mb: 0.25 },
                "& strong": { fontWeight: 600, color: "text.primary" },
                "& code": {
                  bgcolor: (theme) => alpha(theme.palette.text.disabled, 0.15),
                  px: 0.5,
                  borderRadius: "4px",
                  fontSize: 11,
                },
              }}
            >
              <Markdown>{explanation}</Markdown>
            </Box>
          )}

          {/* Error localization section — shows run-on-demand button when
              not yet run, spinner while running, or the highlighted input
              segments when complete. Supports both the cell-based flow
              (dataset / simulate) and the trace-based flow (observe
              drawer) via different IDs. */}
          {hasErrorLocalization && (
            <EvalErrorLocalization
              cellId={cellId}
              observationSpanId={observationSpanId}
              customEvalConfigId={customEvalConfigId}
              projectVersionId={projectVersionId}
              initialAnalysis={initialAnalysis}
              initialStatus={initialStatus}
              initialMessage={
                ev.error_localizer_message || ev.errorLocalizerMessage
              }
              datapoint={ev.datapoint}
              selectedInputKey={ev.selected_input_key || ev.selectedInputKey}
            />
          )}

          {/* Fix with AI — hidden for passed evals (nothing to fix);
              shown for failed and unscored rows whenever expanded. */}
          {showFixWithFalcon && !isPassedEval(ev) && (
            <Button
              size="small"
              variant="outlined"
              startIcon={
                <Iconify icon="solar:stars-minimalistic-linear" width={13} />
              }
              onClick={(e) => {
                e.stopPropagation();
                if (onFixWithFalcon) {
                  onFixWithFalcon({ level: "eval", ev });
                } else {
                  defaultFixNotice();
                }
              }}
              sx={{ alignSelf: "flex-start" }}
            >
              Fix with AI
            </Button>
          )}
        </Box>
      )}
    </>
  );
};

EvalTableRow.propTypes = {
  ev: PropTypes.object.isRequired,
  onSelectSpan: PropTypes.func,
  showSpanColumn: PropTypes.bool,
  onFixWithFalcon: PropTypes.func,
  showFixWithFalcon: PropTypes.bool,
  showErrorLocalization: PropTypes.bool,
  layout: PropTypes.object.isRequired,
};

/**
 * Main shared view. Renders:
 *  - summary bar (pass/fail counts, progress, optional "Fix with AI")
 *  - search + "Add Evals" toolbar
 *  - sticky table header + scrollable rows
 */
const EvalsTabView = ({
  evals,
  onSelectSpan,
  emptyMessage,
  showSpanColumn = true,
  onFixWithFalcon,
  showFixWithFalcon = true,
  showAddEvals = true,
  showErrorLocalization = true,
}) => {
  const [search, setSearch] = useState("");
  // The action column only holds "View span", so a drawer that can't jump to
  // a span gives its width to Score instead.
  const showActions = !!onSelectSpan;
  const list = useMemo(() => (Array.isArray(evals) ? evals : []), [evals]);

  const widthsKey = colWidthsStorageKey(showSpanColumn);
  const columnKeys = showSpanColumn
    ? ["name", "score", "span"]
    : ["name", "score"];
  const [colWidths, setColWidths] = useState(() =>
    readColWidths(widthsKey, columnKeys),
  );
  const layout = columnLayout(colWidths, showSpanColumn, showActions);
  const headerRefs = useRef({});
  const stopDrag = useRef(null);
  useEffect(() => () => stopDrag.current?.(), []);

  const startResize = (key, event) => {
    event.preventDefault();
    const base = Object.fromEntries(
      columnKeys.map((k) => [
        k,
        Math.round(
          headerRefs.current[k]?.getBoundingClientRect().width ||
            COL_MIN_WIDTH[k],
        ),
      ]),
    );
    const startX = event.clientX;
    let latest = null;
    const onMove = (moveEvent) => {
      latest = {
        ...base,
        [key]: Math.max(
          COL_MIN_WIDTH[key],
          base[key] + moveEvent.clientX - startX,
        ),
      };
      setColWidths(latest);
    };
    const onUp = () => {
      stopDrag.current?.();
      if (latest) writeColWidths(widthsKey, latest);
    };
    stopDrag.current = () => {
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
      stopDrag.current = null;
    };
    document.addEventListener("mousemove", onMove);
    document.addEventListener("mouseup", onUp);
  };

  const resetColWidths = () => {
    setColWidths(null);
    writeColWidths(widthsKey, null);
  };

  const resizeHandle = (key) => (
    <Box
      data-testid={`evals-col-resize-${key}`}
      onMouseDown={(event) => startResize(key, event)}
      onDoubleClick={resetColWidths}
      title="Drag to resize. Double-click to reset."
      sx={{
        position: "absolute",
        top: 0,
        bottom: 0,
        right: 0,
        width: 6,
        cursor: "col-resize",
        borderRight: "1px solid",
        borderColor: "divider",
        "&:hover": { bgcolor: "divider" },
      }}
    />
  );

  const counted = useMemo(() => list.filter((e) => !e.removed), [list]);
  const totalPass = useMemo(
    () => counted.filter((e) => evalVerdict(e) === true).length,
    [counted],
  );
  const totalFail = useMemo(
    () => counted.filter((e) => evalVerdict(e) === false).length,
    [counted],
  );
  const passRate =
    counted.length > 0 ? Math.round((totalPass / counted.length) * 100) : 0;

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (e) =>
        (e.eval_name || "").toLowerCase().includes(q) ||
        (e.eval_config_id || "").toLowerCase().includes(q) ||
        (e.spanName || "").toLowerCase().includes(q),
    );
  }, [list, search]);

  if (list.length === 0) {
    return (
      <Box sx={{ textAlign: "center", py: 4, px: 2, color: "text.secondary" }}>
        <Iconify
          icon="solar:chart-2-linear"
          width={29}
          sx={{ mb: 1, opacity: 0.4 }}
        />
        <Typography variant="body2" fontSize={11}>
          {emptyMessage || "No evaluations available"}
        </Typography>
      </Box>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
      {/* Summary bar */}
      <Box
        sx={{
          px: 1.5,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 0.5 }}>
          <Box sx={{ flex: 1 }}>
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.75,
                mb: 0.5,
              }}
            >
              <Typography sx={{ fontSize: 11, fontWeight: 600 }}>
                {totalPass}/{counted.length} passed
              </Typography>
              {totalFail > 0 && (
                <Typography
                  sx={{
                    fontSize: 11,
                    color: "error.main",
                    fontWeight: 500,
                    bgcolor: (theme) => alpha(theme.palette.error.main, 0.08),
                    px: 0.5,
                    py: 0.1,
                    borderRadius: "4px",
                  }}
                >
                  {totalFail} failed
                </Typography>
              )}
            </Box>
            <Box
              sx={{
                height: 4,
                borderRadius: 2,
                bgcolor: (theme) => alpha(theme.palette.text.disabled, 0.12),
                overflow: "hidden",
              }}
            >
              <Box
                sx={{
                  height: "100%",
                  width: `${passRate}%`,
                  bgcolor:
                    passRate >= 80
                      ? "success.main"
                      : passRate >= 50
                        ? "warning.main"
                        : "error.main",
                  borderRadius: 2,
                  transition: "width 200ms",
                }}
              />
            </Box>
          </Box>
        </Box>

        {/* Summary-bar Fix with AI — hidden when every eval passed
            (nothing failing to escalate). Uses isPassedEval so unscored /
            label-based non-passes also keep the button visible (e.g. an
            eval with score=null and no Pass label still shows up as
            non-passing in the "X/N passed" text). */}
        {showFixWithFalcon && list.some((e) => !isPassedEval(e)) && (
          <Button
            size="small"
            variant="outlined"
            startIcon={
              <Iconify icon="solar:stars-minimalistic-linear" width={13} />
            }
            onClick={() => {
              if (onFixWithFalcon) {
                const failing = list.filter((e) => !isPassedEval(e));
                onFixWithFalcon({
                  level: "span",
                  failingEvals: failing,
                  allEvals: list,
                });
              } else {
                defaultFixNotice();
              }
            }}
            sx={{ mt: 1 }}
          >
            Fix with AI
          </Button>
        )}
      </Box>

      {/* Search + Add Evals */}
      <Box
        sx={{
          px: 1.5,
          py: 0.75,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
          display: "flex",
          gap: 0.75,
          alignItems: "center",
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            flex: 1,
            px: 0.75,
            py: 0.25,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "4px",
          }}
        >
          <Iconify
            icon="solar:magnifier-linear"
            width={11}
            color="text.disabled"
          />
          <Box
            component="input"
            placeholder="Search evals..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            sx={{
              border: "none",
              outline: "none",
              flex: 1,
              fontSize: 11,
              color: "text.primary",
              bgcolor: "transparent",
              py: 0.15,
              "&::placeholder": { color: "text.disabled" },
            }}
          />
        </Box>
        {showAddEvals && (
          <Box
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.5,
              px: 1,
              py: 0.35,
              border: "1px dashed",
              borderColor: "divider",
              borderRadius: "4px",
              bgcolor: "background.paper",
              flexShrink: 0,
              opacity: 0.7,
            }}
          >
            <Iconify
              icon="solar:add-circle-linear"
              width={13}
              color="text.disabled"
            />
            <Typography
              sx={{ fontSize: 11, fontWeight: 500, color: "text.disabled" }}
            >
              Add Evals
            </Typography>
            <Box
              sx={{
                px: 0.6,
                py: 0.1,
                borderRadius: "4px",
                bgcolor: (theme) => alpha(theme.palette.success.main, 0.16),
                color: "success.dark",
                fontSize: 11,
                fontWeight: 600,
                letterSpacing: 0.2,
                lineHeight: 1.5,
                whiteSpace: "nowrap",
              }}
            >
              Coming soon
            </Box>
          </Box>
        )}
      </Box>

      {/* Table */}
      <Box sx={{ flex: 1, overflow: "auto" }}>
        <Box
          sx={{
            display: "flex",
            px: 1.5,
            py: 0.5,
            bgcolor: "background.default",
            borderBottom: "1px solid",
            borderColor: "divider",
            position: "sticky",
            top: 0,
            zIndex: 1,
            ...layout.row,
          }}
        >
          <Box sx={{ width: CHEVRON_COL_WIDTH, flexShrink: 0 }} />
          <Typography
            component="div"
            data-testid="evals-col-header-name"
            ref={(el) => {
              headerRefs.current.name = el;
            }}
            sx={{
              ...layout.name,
              position: "relative",
              fontSize: 11,
              fontWeight: 600,
              color: "text.secondary",
              display: "flex",
              alignItems: "center",
              gap: 0.5,
              minWidth: 0,
              pr: 1,
              whiteSpace: "nowrap",
              overflow: "hidden",
            }}
          >
            <Iconify icon="solar:check-circle-linear" width={11} />
            Evaluation metric
            {resizeHandle("name")}
          </Typography>
          <Typography
            component="div"
            data-testid="evals-col-header-score"
            ref={(el) => {
              headerRefs.current.score = el;
            }}
            sx={{
              ...layout.score,
              position: "relative",
              fontSize: 11,
              fontWeight: 600,
              color: "text.secondary",
              pl: 0.5,
              pr: 1,
            }}
          >
            Score
            {resizeHandle("score")}
          </Typography>
          {showSpanColumn && (
            <Typography
              component="div"
              data-testid="evals-col-header-span"
              ref={(el) => {
                headerRefs.current.span = el;
              }}
              sx={{
                ...layout.span,
                position: "relative",
                fontSize: 11,
                fontWeight: 600,
                color: "text.secondary",
                pl: 0.5,
                pr: 1,
              }}
            >
              Span
              {resizeHandle("span")}
            </Typography>
          )}
          {showActions && (
            <Box data-testid="eval-actions-column" sx={layout.action} />
          )}
        </Box>

        {filtered.map((ev) => (
          <EvalTableRow
            key={ev.id || ev.eval_name}
            ev={ev}
            onSelectSpan={onSelectSpan}
            showSpanColumn={showSpanColumn}
            onFixWithFalcon={onFixWithFalcon}
            showFixWithFalcon={showFixWithFalcon}
            showErrorLocalization={showErrorLocalization}
            layout={layout}
          />
        ))}
      </Box>
    </Box>
  );
};

EvalsTabView.propTypes = {
  evals: PropTypes.array,
  onSelectSpan: PropTypes.func,
  emptyMessage: PropTypes.string,
  showSpanColumn: PropTypes.bool,
  onFixWithFalcon: PropTypes.func,
  showFixWithFalcon: PropTypes.bool,
  showAddEvals: PropTypes.bool,
  showErrorLocalization: PropTypes.bool,
};

export default EvalsTabView;
