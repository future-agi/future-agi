import { Alert, Button } from "@mui/material";

import type { ClientNotice } from "src/api/developer/clientLibraries";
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
    <Alert
      severity={isErrorTone ? "error" : "warning"}
      data-notice-tone={tone}
      sx={{ mt: 2, alignItems: "center" }}
      action={
        <Button
          size="small"
          variant="outlined"
          onClick={onOpenGuide}
          sx={{ flexShrink: 0 }}
        >
          Open migration guide
        </Button>
      }
    >
      {noticeMessage(notice)}
    </Alert>
  );
}
