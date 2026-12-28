import { memo, type ReactNode } from "react";
import {
  Box,
  Checkbox,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
} from "@mui/material";

import DraggableColResizer from "src/components/draggable-col-resizer";
import { FILLER, FIXED_WIDTHS } from "./scenarioColumnWidths";
import {
  HEAD_OFFSET,
  leftPinnedEdgeSx,
  numberLeft,
  rightPinnedEdgeSx,
  selectableCheckboxSx,
} from "./scenarioTable.styles";
import { SCENARIOS_COPY } from "./scenarios.constants";

const HEADER_TIPS: Record<string, string> = { Brief: SCENARIOS_COPY.briefTip };
const RIGHT_ALIGNED = new Set(["", "Sub-goals"]);

const edgeLine = (color: string) => ({
  backgroundColor: "transparent",
  "&::after": { bgcolor: color },
});
const RESIZE_HANDLE_SX = {
  position: "absolute",
  top: 0,
  right: 0,
  bottom: 0,
  width: 6,
  height: "auto",
  mx: 0,
  borderRadius: 0,
  "&::after": {
    content: `""`,
    position: "absolute",
    top: 0,
    bottom: 0,
    right: 0,
    width: "2px",
    bgcolor: "transparent",
    transition: "background-color 120ms",
  },
  "&:hover": edgeLine("border.hover"),
  "&:active": edgeLine("border.active"),
};

const alignOf = (column: string) => {
  if (column === "Must pass") return "center";
  return RIGHT_ALIGNED.has(column) ? "right" : "left";
};

export interface ColumnResize {
  onResize: (width: number) => void;
  getCurrentWidth: () => number;
}

interface HeadCellProps {
  column: string;
  width: number;
  locked: boolean;
  resize?: ColumnResize;
  onResizeEnd?: () => void;
  children?: ReactNode;
}

// Memoised per column: ticking a row changes only the checkbox cell, and
// dragging an edge only the column being resized.
const HeadCell = memo(function HeadCell({
  column,
  width,
  locked,
  resize,
  onResizeEnd,
  children,
}: HeadCellProps) {
  const label = column === FILLER ? null : column;
  return (
    <TableCell
      align={alignOf(column)}
      padding={column === "select" ? "checkbox" : "normal"}
      sx={{
        typography: "s3",
        fontWeight: "fontWeightMedium",
        color: "text.subtitle",
        bgcolor: "background.paper",
        borderBottom: "1px solid",
        borderColor: "divider",
        whiteSpace: "nowrap",
        height: HEAD_OFFSET,
        position: "sticky",
        top: 0,
        zIndex: 3,
        ...(column !== FILLER && { width }),
        ...(column === "#" && {
          left: numberLeft(locked),
          zIndex: 4,
          ...leftPinnedEdgeSx,
        }),
        ...(column === "select" && {
          "&.MuiTableCell-paddingCheckbox": {
            width: FIXED_WIDTHS.select,
          },
          pl: 1.5,
          left: 0,
          zIndex: 4,
        }),
        ...(column === "" && {
          right: 0,
          zIndex: 4,
          width: FIXED_WIDTHS[""],
          minWidth: FIXED_WIDTHS[""],
          ...rightPinnedEdgeSx,
        }),
      }}
    >
      {resize ? (
        <>
          <Tooltip arrow title={HEADER_TIPS[column] || ""}>
            <Box sx={{ overflow: "hidden", textOverflow: "ellipsis" }}>
              {column}
            </Box>
          </Tooltip>
          <DraggableColResizer
            onResize={resize.onResize}
            getCurrentWidth={resize.getCurrentWidth}
            onResizeEnd={onResizeEnd}
            minWidth={72}
            maxWidth={800}
            sx={RESIZE_HANDLE_SX}
          />
        </>
      ) : (
        children ?? label
      )}
    </TableCell>
  );
});

interface ScenarioTableHeadProps {
  // The head's labels in order; "select" is the checkboxes and "" the menus.
  columns: string[];
  widthOf: (column: string) => number;
  resizeHandlers: Record<string, ColumnResize | undefined>;
  onResizeEnd: () => void;
  locked: boolean;
  allChecked: boolean;
  someChecked: boolean;
  onToggleAll: () => void;
}

export default function ScenarioTableHead({
  columns,
  widthOf,
  resizeHandlers,
  onResizeEnd,
  locked,
  allChecked,
  someChecked,
  onToggleAll,
}: ScenarioTableHeadProps) {
  return (
    <TableHead>
      <TableRow
        sx={{ "&:last-of-type .MuiTableCell-root": { borderColor: "divider" } }}
      >
        {columns.map((column) => (
          <HeadCell
            key={column || "actions"}
            column={column}
            width={widthOf(column)}
            locked={locked}
            resize={resizeHandlers[column]}
            onResizeEnd={onResizeEnd}
          >
            {column === "select" ? (
              <Checkbox
                size="small"
                checked={allChecked}
                indeterminate={someChecked}
                onChange={onToggleAll}
                sx={selectableCheckboxSx}
              />
            ) : undefined}
          </HeadCell>
        ))}
      </TableRow>
    </TableHead>
  );
}
