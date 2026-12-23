import { Skeleton } from "@mui/material";

export default function LoadingSkeleton() {
  return (
    <Skeleton
      variant="rectangular"
      width="80%"
      sx={{ mx: 1, borderRadius: "4px" }}
      height={15}
    />
  );
}
