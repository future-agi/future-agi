import { Box, Button, Stack, Typography } from "@mui/material";

import type { ClientNotice } from "src/api/developer/clientLibraries";
import Iconify from "src/components/iconify";
import { formatNoticeDate } from "./clientLifecycle";

interface ClientNoticeBannerProps {
  notice: ClientNotice | null | undefined;
  onOpenGuide: () => void;
}

function noticeMessage(notice: ClientNotice): string {
  if (notice.status === "deprecated") {
    const dateText = formatNoticeDate(notice.unsupported_from);
    return dateText
      ? `${notice.client_name} in use · fixes stop ${dateText}`
      : `${notice.client_name} in use · deprecated`;
  }
  if (notice.status === "removed" && notice.removed_in) {
    return `${notice.client_name} removed in ${notice.package} ${notice.removed_in} · calls still work`;
  }
  return `${notice.client_name} no longer supported · calls still work`;
}

export default function ClientNoticeBanner({
  notice,
  onOpenGuide,
}: ClientNoticeBannerProps) {
  if (!notice) return null;

  const isErrorTone =
    notice.status === "unsupported" || notice.status === "removed";
  const tone = isErrorTone ? "danger" : "warning";

  return (
    <Stack
      role="alert"
      data-notice-tone={tone}
      direction={{ xs: "column", sm: "row" }}
      alignItems={{ xs: "flex-start", sm: "center" }}
      justifyContent="space-between"
      spacing={1.5}
      sx={{
        mt: 2.5,
        px: 2,
        py: 1.25,
        border: 1,
        borderRadius: 1,
        bgcolor: `status.${tone}.bg`,
        borderColor: `status.${tone}.border`,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        sx={{ minWidth: 0 }}
      >
        <Box
          component="span"
          sx={{
            display: "inline-flex",
            flexShrink: 0,
            color: `status.${tone}.fg`,
          }}
        >
          <Iconify icon="solar:danger-triangle-linear" width={18} />
        </Box>
        <Typography
          sx={{ typography: "s1", fontWeight: 500, color: "text.primary" }}
        >
          {noticeMessage(notice)}
        </Typography>
      </Stack>

      <Button
        size="small"
        variant="outlined"
        onClick={onOpenGuide}
        sx={{ flexShrink: 0, bgcolor: "background.paper" }}
      >
        Open migration guide
      </Button>
    </Stack>
  );
}
