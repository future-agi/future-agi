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
  const contentOf = (h: string) => {
    if (h === "select")
      return (
        <Checkbox
          size="small"
          checked={allChecked}
          indeterminate={someChecked}
          onChange={onToggleAll}
          sx={selectableCheckboxSx}
        />
      );
    const resize = resizeHandlers[h];
    if (resize)
      return (
        <>
          <Tooltip arrow title={HEADER_TIPS[h] || ""}>
            <Box sx={{ overflow: "hidden", textOverflow: "ellipsis" }}>{h}</Box>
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
      );
    return h === FILLER ? null : h;
  };

  return (
    <TableHead>
      <TableRow
        sx={{ "&:last-of-type .MuiTableCell-root": { borderColor: "divider" } }}
      >
        {columns.map((h) => (
          <TableCell
            key={h || "actions"}
            align={alignOf(h)}
            padding={h === "select" ? "checkbox" : "normal"}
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
              ...(h !== FILLER && { width: widthOf(h) }),
              ...(h === "#" && {
                left: numberLeft(locked),
                zIndex: 4,
                ...leftPinnedEdgeSx,
              }),
              ...(h === "select" && {
                "&.MuiTableCell-paddingCheckbox": {
                  width: FIXED_WIDTHS.select,
                },
                pl: 1.5,
                left: 0,
                zIndex: 4,
              }),
              ...(h === "" && {
                right: 0,
                zIndex: 4,
                width: FIXED_WIDTHS[""],
                minWidth: FIXED_WIDTHS[""],
                ...rightPinnedEdgeSx,
              }),
            }}
          >
            {contentOf(h)}
          </TableCell>
        ))}
      </TableRow>
    </TableHead>
  );
}
