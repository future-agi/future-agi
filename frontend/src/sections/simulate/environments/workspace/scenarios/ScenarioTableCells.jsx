import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";

import StatusBadge from "src/components/status-badge/StatusBadge";
import Iconify from "src/components/iconify";

import { DRAFTS_COPY } from "../workspace.constants";
import { SUB_TASK_SHAPE } from "./scenarios.shapes";
import { normaliseSubTasks } from "./scenarioEditor.constants";
import {
  LIFECYCLE_COPY,
  hasUnsavedChange,
  isUnsavedAddition,
  unsavedReasonId,
} from "./scenarios.constants";
import { isNotMeasured, lifecycleChip, markTitle } from "./lifecycleView";

const LIFECYCLE_ICONS = {
  draft: "solar:shield-warning-linear",
  kept_as_written: "solar:document-text-linear",
  archived: "solar:archive-linear",
  runs_unvalidated: "solar:info-circle-linear",
};
const LIFECYCLE_ICON_COLORS = {
  danger: "status.danger.fg",
  warning: "status.warning.fg",
  neutral: "text.secondary",
};

// A proved scenario whose check reads evidence this agent doesn't give; the Status section says which.
export function NotMeasuredChip({ lifecycle }) {
  if (!isNotMeasured(lifecycle)) return null;
  return (
    <StatusBadge
      status="not_measured"
      role="warning"
      label={LIFECYCLE_COPY.notMeasured}
      size="sm"
      dot={false}
    />
  );
}
NotMeasuredChip.propTypes = { lifecycle: PropTypes.object };

function Mark({ icon, label, title, color, testId }) {
  return (
    <Tooltip arrow title={title}>
      <Box
        role="img"
        aria-label={label}
        data-testid={testId}
        sx={{ display: "flex", flexShrink: 0, color }}
      >
        <Iconify icon={icon} width={14} />
      </Box>
    </Tooltip>
  );
}
Mark.propTypes = {
  icon: PropTypes.string,
  label: PropTypes.string,
  title: PropTypes.string,
  color: PropTypes.string,
  testId: PropTypes.string,
};

// A row's state as one small mark, its name and reason on hover, so the scenario's name keeps its room. Active rows
// get none.
export function LifecycleMark({ lifecycle, validating = false }) {
  if (validating) {
    return (
      <Tooltip arrow describeChild title={LIFECYCLE_COPY.validate.rowHint}>
        <Box component="span" sx={{ display: "flex", flexShrink: 0 }}>
          <StatusBadge
            status="running"
            label={LIFECYCLE_COPY.validate.rowValidating}
            size="sm"
          />
        </Box>
      </Tooltip>
    );
  }
  const chip = lifecycleChip(lifecycle);
  if (!chip) {
    if (!isNotMeasured(lifecycle)) return null;
    return (
      <Mark
        icon="solar:eye-closed-linear"
        label={LIFECYCLE_COPY.notMeasured}
        title={`${LIFECYCLE_COPY.notMeasured}${lifecycle.warning_text ? `: ${lifecycle.warning_text}` : ""}`}
        color={LIFECYCLE_ICON_COLORS.warning}
        testId="not-measured-mark"
      />
    );
  }
  return (
    <Mark
      icon={LIFECYCLE_ICONS[chip.key]}
      label={chip.label}
      title={markTitle(chip)}
      color={LIFECYCLE_ICON_COLORS[chip.tone]}
      testId="lifecycle-mark"
    />
  );
}
LifecycleMark.propTypes = {
  lifecycle: PropTypes.object,
  // A running validation is proving this row.
  validating: PropTypes.bool,
};

// "Unsaved" on a row the unsaved changes add or change; an added row also says
// why it can't be selected.
export function UnsavedMark({ row }) {
  if (!hasUnsavedChange(row)) return null;
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      sx={{ flexShrink: 0 }}
    >
      <StatusBadge
        status="unsaved"
        role="warning"
        label={DRAFTS_COPY.unsaved}
        size="sm"
        dot={false}
      />
      {isUnsavedAddition(row) && (
        <Typography
          id={unsavedReasonId(row)}
          sx={{ typography: "s3", color: "text.subtitle" }}
        >
          {DRAFTS_COPY.saveToRun}
        </Typography>
      )}
    </Stack>
  );
}
UnsavedMark.propTypes = {
  row: PropTypes.shape({ id: PropTypes.string, draftChange: PropTypes.string }),
};

export function SourceChip({ label }) {
  if (!label) return null;
  return (
    <Typography
      component="span"
      noWrap
      sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
    >
      {label}
    </Typography>
  );
}
SourceChip.propTypes = { label: PropTypes.string };

// Attach a tooltip to a truncated line so hovering reveals the full value. Kept
// thin — the tooltip lives at the row level, not per-Typography, so the same
// wrapper gates both single-line noWrap labels and multi-line clamped bodies.
export function TruncTooltip({ title, children }) {
  if (!title) return children;
  return (
    <Tooltip
      arrow
      enterDelay={300}
      title={
        <Box sx={{ typography: "s3", whiteSpace: "pre-wrap", wordBreak: "break-word", maxWidth: 460 }}>
          {title}
        </Box>
      }
    >
      <Box sx={{ minWidth: 0 }}>{children}</Box>
    </Tooltip>
  );
}
TruncTooltip.propTypes = { title: PropTypes.node, children: PropTypes.node };

// Multi-line text cell — clamped to `lines` (from the row height; 0 shows it
// all) so the row stays a predictable height, full content one hover away.
// Empty values render as an em-dash.
export function ClampCell({ text, lines = 3 }) {
  const value = text || "-";
  return (
    <TruncTooltip title={text}>
      <Typography
        sx={{
          typography: "s1",
          color: "text.secondary",
          wordBreak: "break-word",
          ...(lines > 0 && {
            display: "-webkit-box",
            WebkitLineClamp: lines,
            WebkitBoxOrient: "vertical",
            overflow: "hidden",
          }),
        }}
      >
        {value}
      </Typography>
    </TruncTooltip>
  );
}
ClampCell.propTypes = { text: PropTypes.string, lines: PropTypes.number };

// Compact Prototype Sub-goals cell: right-aligned tabular "passed/N" or "–/N"
// with the full numbered list on hover.
export function SubTasksCell({ subTasks }) {
  const list = normaliseSubTasks(subTasks);
  if (!list.length) {
    return (
      <Typography sx={{ typography: "s3", color: "text.subtitle" }}>—</Typography>
    );
  }
  const rawItems = Array.isArray(subTasks) ? subTasks : [];
  const gradedItems = rawItems.filter(
    (item) =>
      typeof item === "object" &&
      item !== null &&
      typeof item.held === "boolean",
  );
  const hasGraded = gradedItems.length > 0;
  const passedCount = gradedItems.filter((item) => item.held).length;
  const isPartial = hasGraded && passedCount < list.length;
  const fullList = list.map((st, i) => `${i + 1}. ${st.label}`).join("\n");

  return (
    <TruncTooltip title={fullList}>
      <Typography
        sx={{
          typography: "s3",
          color: "text.secondary",
          fontVariantNumeric: "tabular-nums",
          whiteSpace: "nowrap",
        }}
      >
        {hasGraded ? (
          <>
            <Box
              component="span"
              sx={{
                fontWeight: isPartial
                  ? "fontWeightSemiBold"
                  : "fontWeightRegular",
                color: isPartial ? "text.primary" : "text.secondary",
              }}
            >
              {passedCount}
            </Box>
            {`/${list.length}`}
          </>
        ) : (
          `–/${list.length}`
        )}
      </Typography>
    </TruncTooltip>
  );
}
SubTasksCell.propTypes = { subTasks: PropTypes.arrayOf(SUB_TASK_SHAPE) };
