import type { ReactNode } from "react";
import {
  Box,
  Checkbox,
  Stack,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import {
  CALL_DETAILS_COL_WIDTH,
  CHECKBOX_COL_WIDTH,
  EVAL_COL_MIN_WIDTH,
  GROUP_BAND_PX,
  TRACE_COLUMNS,
  TRACE_HEAD_WIDTH,
  bandCellSx,
  callDetailsWidthSx,
  headCellSx,
  metricColWidthSx,
  neutralCheckboxSx,
  pinnedEdgeSx,
  pinnedLeftSx,
} from "./traceTable.constants";
import type { ScoredColumn, TableSelection } from "./traceTable.types";

const HEAD_WIDTHS: Record<string, number> = TRACE_HEAD_WIDTH;
const headSx = { ...headCellSx, top: GROUP_BAND_PX };
// The head row centres its labels, so its box is centred too, level with
// "Use case" rather than at the top like the call rows' boxes.
const checkboxHeadSx = {
  width: CHECKBOX_COL_WIDTH,
  minWidth: CHECKBOX_COL_WIDTH,
  maxWidth: CHECKBOX_COL_WIDTH,
  px: 1,
  textAlign: "center",
  verticalAlign: "middle",
};
// 360px header cell minus 12px left/right padding and 1px left divider.
const callDetailsHeadInnerSx = {
  maxWidth: CALL_DETAILS_COL_WIDTH - 25,
  overflow: "hidden",
  textOverflow: "ellipsis",
};

interface BandSegment {
  name: string;
  span: number;
  pinned?: boolean;
}

// The band above the head row: one segment per run of columns sharing a
// group, in column order, then the scored columns under their own names.
function bandSegmentsOf(
  cellKeys: string[],
  subGoalCount: number,
  evalCount: number,
  isBenchmark: boolean,
) {
  const segments = TRACE_COLUMNS.filter((c) => cellKeys.includes(c.key)).reduce<
    BandSegment[]
  >((acc, c) => {
    const groupName =
      isBenchmark && c.group === "Scenario details" ? "Task details" : c.group;
    const last = acc[acc.length - 1];
    if (last && last.name === groupName) last.span += 1;
    else
      acc.push({ name: groupName, span: 1, pinned: c.key === "callDetails" });
    return acc;
  }, []);
  if (subGoalCount)
    segments.push({ name: "Sub-goal Results", span: subGoalCount });
  if (evalCount) segments.push({ name: "Evaluations", span: evalCount });
  return segments;
}

interface TraceTableHeadProps {
  cellKeys: string[];
  // The sub-goal columns shown, then the evaluations.
  scoredColumns: ScoredColumn[];
  evals: ScoredColumn[];
  firstColumnLabel: string;
  renderEvalHeaderAction?: ((column: ScoredColumn) => ReactNode) | null;
  selection?: TableSelection | null;
  isBenchmark: boolean;
}

export default function TraceTableHead({
  cellKeys,
  scoredColumns,
  evals,
  firstColumnLabel,
  renderEvalHeaderAction = null,
  selection = null,
  isBenchmark,
}: TraceTableHeadProps) {
  const showCallDetails = cellKeys.includes("callDetails");
  const pinnedCallDetailsHeadSx = {
    ...callDetailsWidthSx,
    ...pinnedLeftSx,
    ...pinnedEdgeSx,
    left: selection ? CHECKBOX_COL_WIDTH : 0,
    zIndex: 4,
  };
  const bandSegments = bandSegmentsOf(
    cellKeys,
    scoredColumns.length - evals.length,
    evals.length,
    isBenchmark,
  );
  return (
    <TableHead>
      {bandSegments.length > 0 && (
        <TableRow>
          {selection && (
            <TableCell
              sx={{
                ...bandCellSx,
                ...pinnedLeftSx,
                ...(!showCallDetails && pinnedEdgeSx),
                width: CHECKBOX_COL_WIDTH,
                minWidth: CHECKBOX_COL_WIDTH,
                maxWidth: CHECKBOX_COL_WIDTH,
                px: 1,
                zIndex: 4,
              }}
            />
          )}
          {bandSegments.map((segment) => (
            <TableCell
              key={segment.name}
              colSpan={segment.span}
              sx={{
                ...bandCellSx,
                ...(segment.pinned && pinnedCallDetailsHeadSx),
              }}
            >
              {segment.pinned ? (
                <Box sx={callDetailsHeadInnerSx}>{segment.name}</Box>
              ) : (
                segment.name
              )}
            </TableCell>
          ))}
        </TableRow>
      )}
      <TableRow>
        {selection && (
          <TableCell
            sx={{
              ...headSx,
              ...checkboxHeadSx,
              ...pinnedLeftSx,
              ...(!showCallDetails && pinnedEdgeSx),
              zIndex: 4,
            }}
          >
            <Checkbox
              size="small"
              checked={selection.pageChecked}
              indeterminate={selection.pageIndeterminate}
              disabled={!selection.pageSelectable}
              onChange={(e) => selection.onTogglePage(e.target.checked)}
              inputProps={{
                "aria-label": "Select all calls on this page",
              }}
              sx={{ p: 0.25, ...neutralCheckboxSx }}
            />
          </TableCell>
        )}
        {cellKeys.map((key) => {
          const colLabel =
            key === "callDetails"
              ? firstColumnLabel
              : isBenchmark && key === "scenario"
                ? "Task"
                : TRACE_COLUMNS.find((c) => c.key === key)?.label;
          return (
            <TableCell
              key={key}
              sx={{
                ...headSx,
                width: HEAD_WIDTHS[key],
                ...metricColWidthSx(key),
                ...(key === "callDetails" && pinnedCallDetailsHeadSx),
              }}
            >
              {key === "callDetails" ? (
                <Box sx={callDetailsHeadInnerSx}>{colLabel}</Box>
              ) : (
                colLabel
              )}
            </TableCell>
          );
        })}
        {scoredColumns.map((e) => {
          // Sub-goal columns share this row but aren't evals, so only
          // an eval's own column gets the action.
          const action =
            renderEvalHeaderAction && evals.includes(e)
              ? renderEvalHeaderAction(e)
              : null;
          const name = (
            <OverflowTooltip title={e.name}>
              <Typography
                noWrap
                sx={{
                  typography: "s2",
                  fontWeight: "fontWeightMedium",
                  color: "text.secondary",
                  ...(action && { flex: 1, minWidth: 0 }),
                }}
              >
                {e.name}
              </Typography>
            </OverflowTooltip>
          );
          return (
            <TableCell
              key={e.id}
              sx={{
                ...headSx,
                width: EVAL_COL_MIN_WIDTH,
                minWidth: EVAL_COL_MIN_WIDTH,
              }}
            >
              {action ? (
                <Stack direction="row" alignItems="center" spacing={0.5}>
                  {name}
                  <Box sx={{ flexShrink: 0 }}>{action}</Box>
                </Stack>
              ) : (
                name
              )}
            </TableCell>
          );
        })}
      </TableRow>
    </TableHead>
  );
}
