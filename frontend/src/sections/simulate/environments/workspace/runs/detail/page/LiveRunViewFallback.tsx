import { Skeleton, Stack } from "@mui/material";

export default function LiveRunViewFallback() {
  return (
    <Stack
      data-testid="live-run-view-loading"
      spacing={2}
      sx={{ p: 2.5, width: "100%" }}
    >
      <Skeleton variant="rounded" height={56} />
      <Stack direction="row" spacing={2} sx={{ minHeight: 360 }}>
        <Skeleton variant="rounded" width={260} height={360} />
        <Skeleton variant="rounded" sx={{ flex: 1 }} height={360} />
      </Stack>
    </Stack>
  );
}
