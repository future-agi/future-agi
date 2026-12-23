import { memo, type KeyboardEvent, type RefObject } from "react";
import { Checkbox, Fade, TableCell, TableRow } from "@mui/material";
import type { Theme } from "@mui/material/styles";

import {
  CHECKBOX_COL_WIDTH,
  GROUP_BAND_PX,
  GROUP_ROW_PX,
  HEAD_ROW_PX,
  bodyCellSx,
  neutralCheckboxSx,
  pinnedEdgeSx,
  pinnedLeftSx,
  rowFocusSx,
} from "./traceTable.constants";
import { EvalCell, TraceCell } from "./traceRowCells";
import type { ScoredColumn, TraceTask } from "./traceTable.types";

// The narrow first column that holds a call's tick when rows can be selected.
const checkboxCellSx = {
  ...bodyCellSx,
  ...pinnedLeftSx,
  zIndex: 1,
  width: CHECKBOX_COL_WIDTH,
  minWidth: CHECKBOX_COL_WIDTH,
  maxWidth: CHECKBOX_COL_WIDTH,
  px: 1,
  textAlign: "center",
};
// The row's open-call tint, layered over the opaque base of sticky cells.
const activeTintSx = {
  backgroundImage: (th: Theme) =>
    `linear-gradient(${th.palette.action.selected}, ${th.palette.action.selected})`,
};

interface TraceRowProps {
  task: TraceTask;
  // The fixed columns shown, in order.
  cellKeys: string[];
  scoredColumns: ScoredColumn[];
  onOpen?: (task: TraceTask) => void;
  // Its call is the one open in the drawer.
  active: boolean;
  activeRowRef: RefObject<HTMLTableRowElement>;
  // The table has a tick column, and whether this row can be ticked and is.
  tickColumn: boolean;
  canTick: boolean;
  ticked: boolean;
  onTick?: (task: TraceTask) => void;
  // Whether its group is open; undefined where rows aren't grouped.
  groupOpen?: boolean;
  reduceMotion: boolean;
  chatRun: boolean;
  isBenchmark: boolean;
}

// One call's row. Memoised, so ticking a row or opening a menu renders the
// rows it changes and not the whole page: every prop has to keep its identity
// between renders.
function TraceRow({
  task,
  cellKeys,
  scoredColumns,
  onOpen,
  active,
  activeRowRef,
  tickColumn,
  canTick,
  ticked,
  onTick,
  groupOpen,
  reduceMotion,
  chatRun,
  isBenchmark,
}: TraceRowProps) {
  const callDetailsCellSx = {
    ...pinnedLeftSx,
    ...pinnedEdgeSx,
    left: tickColumn ? CHECKBOX_COL_WIDTH : 0,
    zIndex: 1,
    ...(active && activeTintSx),
  };
  const openOnEnter = (event: KeyboardEvent) => {
    if (event.target !== event.currentTarget || event.key !== "Enter") return;
    event.preventDefault();
    onOpen?.(task);
  };
  const row = (
    <TableRow
      ref={active ? activeRowRef : undefined}
      aria-selected={active}
      // The cells open the call on a click; the row does on Enter.
      tabIndex={onOpen ? 0 : undefined}
      onKeyDown={onOpen ? openOnEnter : undefined}
      sx={{
        cursor: "pointer",
        bgcolor: active ? "action.selected" : "transparent",
        // Scrolled into view below the pinned head and group rows, not under.
        scrollMarginTop: GROUP_BAND_PX + HEAD_ROW_PX + GROUP_ROW_PX,
        ...rowFocusSx,
      }}
    >
      {tickColumn && (
        // The tick is its own control: this cell has no open-the-call click,
        // and a row click elsewhere opens the call without touching it.
        <TableCell
          sx={{
            ...checkboxCellSx,
            ...(!cellKeys.includes("callDetails") && pinnedEdgeSx),
            ...(active && activeTintSx),
          }}
        >
          {canTick && (
            <Checkbox
              size="small"
              checked={ticked}
              onChange={() => onTick?.(task)}
              inputProps={{ "aria-label": `Select ${task.scenario}` }}
              sx={{ p: 0.25, ...neutralCheckboxSx }}
            />
          )}
        </TableCell>
      )}
      {cellKeys.map((key) => (
        <TraceCell
          key={key}
          columnKey={key}
          task={task}
          onOpen={onOpen}
          cellSx={key === "callDetails" ? callDetailsCellSx : undefined}
          chatRun={chatRun}
          isBenchmark={isBenchmark}
        />
      ))}
      {scoredColumns.map((e) => (
        <EvalCell key={e.id} column={e} task={task} onOpen={onOpen} />
      ))}
    </TableRow>
  );
  if (groupOpen === undefined) return row;
  return (
    <Fade
      in={groupOpen}
      appear={false}
      timeout={reduceMotion ? 0 : undefined}
      unmountOnExit
    >
      {row}
    </Fade>
  );
}

export default memo(TraceRow);
