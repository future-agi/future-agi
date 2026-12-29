import { Alert, Box, Button, Stack, Typography } from "@mui/material";

import { CALL_PLAYER_COPY } from "../callPlayer.constants";

interface CallEvidenceErrorProps {
  isFetching: boolean;
  onRetryEvidence: (() => void) | null;
}

export default function CallEvidenceError({
  isFetching,
  onRetryEvidence,
}: CallEvidenceErrorProps) {
  return (
    <Box data-testid="call-evidence-error" sx={{ p: 2.5 }}>
      <Alert severity="error">
        <Stack spacing={1} alignItems="flex-start">
          <Box>
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              {CALL_PLAYER_COPY.evidenceErrorTitle}
            </Typography>
            <Typography sx={{ typography: "s3", mt: 0.25 }}>
              {CALL_PLAYER_COPY.evidenceErrorBody}
            </Typography>
          </Box>
          {onRetryEvidence && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={isFetching}
              onClick={onRetryEvidence}
              data-testid="call-evidence-retry"
            >
              {isFetching
                ? CALL_PLAYER_COPY.retryingLabel
                : CALL_PLAYER_COPY.retryLabel}
            </Button>
          )}
        </Stack>
      </Alert>
    </Box>
  );
}
