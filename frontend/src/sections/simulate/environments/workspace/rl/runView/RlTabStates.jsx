import PropTypes from "prop-types";
import {
  Box,
  Button,
  Skeleton,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state/ErrorState";
import { withStockDensity } from "src/theme/stock-density";
import { ROW_HEIGHT as STOCK_ROW_HEIGHT } from "src/theme/stock-density/sizes";
import { RL_COPY, RL_TABLE_SX, rlErrorDetail } from "../rl.constants";

const bar = { bgcolor: "divider" };

// A tab's table while it loads: its real headers, a bar per cell.
function RlTableSkeletonBase({ headers, rows = 6, tableSx = null }) {
  return (
    <Box aria-busy="true" data-testid="rl-tab-skeleton">
      <Table
        size="small"
        sx={{
          ...RL_TABLE_SX,
          "& td": {
            ...RL_TABLE_SX["& td"],
            height: STOCK_ROW_HEIGHT.default,
          },
          ...tableSx,
        }}
      >
        <TableHead>
          <TableRow>
            {headers.map(({ label, sx }) => (
              <TableCell key={label} sx={sx}>
                {label}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {Array.from({ length: rows }, (_, row) => (
            <TableRow key={row}>
              {headers.map(({ label, sx, width = 48 }) => (
                <TableCell key={label} sx={sx}>
                  <Skeleton
                    variant="text"
                    width={width}
                    sx={{
                      ...bar,
                      ...(sx?.textAlign === "right" && { ml: "auto" }),
                    }}
                  />
                </TableCell>
              ))}
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}
RlTableSkeletonBase.propTypes = {
  headers: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      sx: PropTypes.object,
      width: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    }),
  ).isRequired,
  rows: PropTypes.number,
  // The loaded table's own layout (a fixed one), so its columns sit where they will land.
  tableSx: PropTypes.object,
};

export const RlTableSkeleton = withStockDensity(RlTableSkeletonBase);

export function RlTabError({ title, error = null, onRetry }) {
  return (
    <ErrorState
      title={title}
      detail={rlErrorDetail(error)}
      action={
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
          onClick={onRetry}
        >
          {RL_COPY.retry}
        </Button>
      }
    />
  );
}
RlTabError.propTypes = {
  title: PropTypes.string.isRequired,
  // The failed read's error, for the backend's message.
  error: PropTypes.object,
  onRetry: PropTypes.func.isRequired,
};

// Same frame as the Training runs empty line.
export function RlTabEmpty({ children }) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        minHeight: 72,
        px: 2,
      }}
    >
      <Typography
        sx={{ typography: "s2", color: "text.tertiary", textAlign: "center" }}
      >
        {children}
      </Typography>
    </Box>
  );
}
RlTabEmpty.propTypes = { children: PropTypes.node };
