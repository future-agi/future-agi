/* eslint-disable react/prop-types */
import { Box, CircularProgress, IconButton, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useClassicDensity } from "src/theme/classic-density";

/**
 * Pagination footer for DataTable.
 *
 * Props:
 *  page        — 0-indexed current page
 *  pageSize    — rows per page
 *  total       — total row count from server
 *  onPageChange     — (newPage) => void
 *  onPageSizeChange — (newSize) => void
 *  pageSizeOptions  — [10, 25, 50]
 *
 * Optional:
 *  pageCount — known page count when the server has no exact total (cursor
 *              paging). Replaces "from–to of total" with "Page N of M".
 *  totalIsLowerBound — the server stopped counting: shows "of N+" and keeps
 *              Next enabled past `total`'s pages.
 *  disabled  — freeze every control (a page is in flight).
 *  loading   — show a "Loading page…" status next to the controls.
 *  leading   — node pinned to the left edge (e.g. a Stop button).
 *  sx        — extra styles for the footer.
 *
 * @param {{
 *   page?: number,
 *   pageSize?: number,
 *   total?: number,
 *   onPageChange?: (newPage: number) => void,
 *   onPageSizeChange?: (newSize: number) => void,
 *   pageSizeOptions?: number[],
 *   pageCount?: number | null,
 *   totalIsLowerBound?: boolean,
 *   disabled?: boolean,
 *   loading?: boolean,
 *   leading?: import("react").ReactNode,
 *   sx?: import("@mui/system").SystemStyleObject<import("@mui/material/styles").Theme>,
 * }} props
 */
export default function DataTablePagination({
  page = 0,
  pageSize = 25,
  total = 0,
  onPageChange,
  onPageSizeChange,
  pageSizeOptions = [10, 25, 50],
  pageCount,
  totalIsLowerBound = false,
  disabled = false,
  loading = false,
  leading,
  sx,
}) {
  const classic = useClassicDensity();
  const from = total > 0 ? page * pageSize + 1 : 0;
  const to = Math.min((page + 1) * pageSize, total);
  const isFirstPage = page === 0;
  const isLastPage =
    pageCount != null
      ? page + 1 >= pageCount
      : !totalIsLowerBound && (page + 1) * pageSize >= total;
  const summary =
    pageCount != null
      ? `Page ${page + 1} of ${pageCount}`
      : total > 0
        ? `${from}–${to} of ${total}${totalIsLowerBound ? "+" : ""}`
        : "0 of 0";

  return (
    <Box
      sx={{
        display: "flex",
        flexWrap: "wrap",
        justifyContent: "flex-end",
        alignItems: "center",
        gap: 2,
        minHeight: 44,
        py: 1,
        px: 2,
        typography: "body_sm",
        color: "text.secondary",
        flexShrink: 0,
        borderTop: "1px solid",
        borderColor: "divider",
        ...sx,
      }}
    >
      {leading}
      {loading ? (
        <Box
          role="status"
          aria-live="polite"
          sx={{ display: "flex", alignItems: "center", gap: 1, mr: "auto" }}
        >
          <CircularProgress size={14} />
          <Typography variant="body2" color="text.secondary">
            Loading page…
          </Typography>
        </Box>
      ) : (
        <Box sx={{ mr: "auto" }} />
      )}
      <Box component="span">
        Rows per page:
        <Box
          component="select"
          value={pageSize}
          disabled={disabled}
          aria-label="Rows per page"
          onChange={(e) => onPageSizeChange?.(parseInt(e.target.value, 10))}
          sx={{
            ml: 1,
            border: "none",
            background: "transparent",
            color: "text.primary",
            typography: "body_sm",
            cursor: "pointer",
            "&:focus-visible": {
              outline: (theme) =>
                `2px solid ${theme.palette.border?.focus || theme.palette.primary.main}`,
              outlineOffset: 2,
            },
          }}
        >
          {pageSizeOptions.map((n) => (
            <option key={n} value={n}>
              {n}
            </option>
          ))}
        </Box>
      </Box>

      <Typography variant="body2" color="text.secondary">
        {summary}
      </Typography>

      <IconButton
        size="small"
        disabled={disabled || isFirstPage}
        onClick={() => onPageChange?.(page - 1)}
        aria-label="Previous page"
      >
        <Iconify icon="solar:alt-arrow-left-linear" width={classic ? 20 : 18} />
      </IconButton>
      <IconButton
        size="small"
        disabled={disabled || isLastPage}
        onClick={() => onPageChange?.(page + 1)}
        aria-label="Next page"
      >
        <Iconify
          icon="solar:alt-arrow-right-linear"
          width={classic ? 20 : 18}
        />
      </IconButton>
    </Box>
  );
}
