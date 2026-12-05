import { Alert, AlertTitle, Box, Button, Stack, Typography } from "@mui/material";

import { rlError, type RlActionKind, type RlErrorEntry } from "../rlErrors";

interface RefusalNoticeProps {
  code?: string | null;
  entry?: RlErrorEntry | null;
  onAction?: (kind: RlActionKind) => void;
  // Replaces the entry's body, for refusals that name something ("This key belongs to …").
  body?: string;
  severity?: "warning" | "info" | "error";
}

/*
  One refusal or failure, in the words of rlErrors.ts: a title, what to do,
  the backend's code in small text, and the three facts (retries by itself?
  charged? the button that fixes it).
*/
export default function RefusalNotice({ code, entry, onAction, body, severity = "warning" }: RefusalNoticeProps) {
  const e = entry ?? rlError(code);
  if (!e) return null;
  const shownCode = code ?? e.codes[0];
  return (
    <Alert
      severity={severity}
      data-testid={`rl-refusal-${e.id}`}
      action={
        e.action && onAction ? (
          <Button size="small" color="inherit" variant="outlined" onClick={() => onAction(e.action!.kind)} sx={{ whiteSpace: "nowrap" }}>
            {e.action.label}
          </Button>
        ) : undefined
      }
    >
      <AlertTitle sx={{ typography: "s1", fontWeight: 500 }}>{e.title}</AlertTitle>
      <Typography sx={{ typography: "s1" }}>{body ?? e.body}</Typography>
      <Stack direction="row" spacing={1.5} sx={{ mt: 0.5, flexWrap: "wrap" }}>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>Retries by itself: {e.retries}</Typography>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>Charged: {e.charged}</Typography>
        <Box component="code" sx={{ typography: "s3", color: "text.tertiary", fontFamily: "monospace" }}>
          {shownCode}
          {e.status ? ` (${e.status})` : ""}
        </Box>
      </Stack>
    </Alert>
  );
}
