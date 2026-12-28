import { Pagination, Stack, Typography } from "@mui/material";
import { PAGE_SIZE } from "./useTraceCalls";

export default function TracePager({
  page,
  count,
  totalPages,
  onPageChange,
}: {
  page: number;
  count: number;
  totalPages: number;
  onPageChange: (page: number) => void;
}) {
  const rangeStart = count ? (page - 1) * PAGE_SIZE + 1 : 0;
  const rangeEnd = Math.min(page * PAGE_SIZE, count);
  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      flexWrap="wrap"
      gap={1}
      sx={{
        px: 2,
        py: 1.5,
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography
        sx={{
          typography: "s3",
          color: "text.subtitle",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        Showing {rangeStart.toLocaleString()}–{rangeEnd.toLocaleString()} of{" "}
        {count.toLocaleString()}
      </Typography>
      <Pagination
        size="small"
        shape="rounded"
        count={totalPages}
        page={page}
        onChange={(_, value) => onPageChange(value)}
        siblingCount={1}
        boundaryCount={1}
      />
    </Stack>
  );
}
