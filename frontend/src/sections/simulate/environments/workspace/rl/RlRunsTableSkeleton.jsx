import {
  Box,
  Skeleton,
  Table,
  TableBody,
  TableCell,
  TableRow,
} from "@mui/material";
import { RlRunsHead } from "./RlRunsTable";
import {
  LAST_ROW_OPEN,
  RL_HEADERS,
  RL_RUNS_FRAME_SX,
  RL_TABLE_SX,
  RUN_NAME_CELL_SX,
} from "./rl.constants";
import { withStockDensity } from "src/theme/stock-density";

// A full page: ten rows, then the pager.
const ROWS = 10;
// Held-out at the narrow frame's 100px cap, so its column matches the loaded one.
const BAR_WIDTHS = [null, 40, 32, 72, 100, 64, 24, 36, 56];
const bar = { bgcolor: "divider" };

function RlRunsTableSkeleton() {
  return (
    <Box aria-busy="true" data-testid="rl-runs-skeleton">
      {/* RlRunsTable's scroll frame, so columns sit where the loaded table puts them. */}
      <Box sx={RL_RUNS_FRAME_SX}>
        <Table size="small" sx={{ ...RL_TABLE_SX, ...LAST_ROW_OPEN }}>
          <RlRunsHead />
          <TableBody>
            {Array.from({ length: ROWS }, (_, row) => (
              <TableRow key={row}>
                <TableCell padding="checkbox">
                  {/* The checkbox's 26px box: an 18px icon and 4px round it (a margin, since the cell zeroes its child's padding). */}
                  <Skeleton
                    variant="rounded"
                    width={18}
                    height={18}
                    sx={{ ...bar, m: 0.5, borderRadius: "4px" }}
                  />
                </TableCell>
                {RL_HEADERS.map(({ label, sx }, column) => (
                  <TableCell
                    key={label}
                    sx={column === 0 ? RUN_NAME_CELL_SX : sx}
                  >
                    <Skeleton
                      variant="text"
                      width={column === 0 ? "50%" : BAR_WIDTHS[column]}
                      sx={{
                        ...bar,
                        ...(sx?.textAlign === "right" && { ml: "auto" }),
                      }}
                    />
                    {/* Run's second line: what the run trains. */}
                    {column === 0 && (
                      <Skeleton
                        variant="text"
                        width={64}
                        sx={{ ...bar, typography: "s3" }}
                      />
                    )}
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Box>
      <Box
        sx={{
          minHeight: 44,
          px: 2,
          display: "flex",
          alignItems: "center",
          justifyContent: "flex-end",
          borderTop: 1,
          borderColor: "divider",
        }}
      >
        <Skeleton variant="text" width={160} sx={bar} />
      </Box>
    </Box>
  );
}

export default withStockDensity(RlRunsTableSkeleton);
