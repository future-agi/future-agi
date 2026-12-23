import { Box, Button, Typography } from "@mui/material";
import { LIST_CURSOR_CONTINUATION_NOTICE } from "src/sections/projects/LLMTracing/listCursorPagination";

interface CallLogsNoticesProps {
  paused: boolean;
  onContinue: () => void;
  readMessage: string | null;
}

// What the list says above its rows when a read is unfinished or failed.
export default function CallLogsNotices({
  paused,
  onContinue,
  readMessage,
}: CallLogsNoticesProps) {
  return (
    <>
      {paused && (
        <Box
          role="status"
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1,
            px: 1.5,
            py: 0.75,
            color: "text.secondary",
            bgcolor: "action.hover",
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography variant="caption">
            {LIST_CURSOR_CONTINUATION_NOTICE}
          </Typography>
          <Button size="small" variant="outlined" onClick={onContinue}>
            Continue search
          </Button>
        </Box>
      )}
      {readMessage && (
        <Box
          role="status"
          sx={{
            px: 1.5,
            py: 0.75,
            fontSize: 11,
            color: "status.warning.fg",
            bgcolor: "status.warning.bg",
            borderBottom: "1px solid",
            borderColor: "status.warning.border",
          }}
        >
          {readMessage}
        </Box>
      )}
    </>
  );
}
