import { Box, Skeleton, Typography } from "@mui/material";

// Padding matches CallLogsCellRenderer.jsx so custom-col cells align with
// the rest of the row.
export function CustomColCellRenderer({ value }: { value?: unknown }) {
  const display = value == null || value === "" ? "-" : value;
  return (
    <Box
      sx={{
        px: 1.5,
        py: 0.5,
        display: "flex",
        alignItems: "center",
        height: "100%",
      }}
    >
      <Typography variant="body2" sx={{ fontSize: 11 }} noWrap>
        {String(display)}
      </Typography>
    </Box>
  );
}

export function CustomColLoadingSkeleton() {
  return (
    <Skeleton
      variant="rectangular"
      width="80%"
      height={15}
      sx={{ mx: 1, borderRadius: "4px" }}
    />
  );
}
