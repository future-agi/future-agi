import { Box, Stack, Tooltip, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { LIVE_TRIAL_VERDICT } from "src/api/simulate-environments/liveRun.constants";
import type {
  LiveTrialEndedReasonApi,
  LiveTrialRowApiVerdict,
} from "src/generated/api-contracts/api.schemas";
import {
  CALL_FAILURE_DOMAIN,
  CALL_PLAYER_COPY,
  NORMAL_ENDED_REASON_CODES,
} from "../callPlayer.constants";

interface EndedReasonDividerProps {
  endedReason: LiveTrialEndedReasonApi;
  verdict: LiveTrialRowApiVerdict;
}

function endedReasonToneColor(
  endedReason: LiveTrialEndedReasonApi,
  verdict: LiveTrialRowApiVerdict,
) {
  if (
    verdict === LIVE_TRIAL_VERDICT.PASSED ||
    NORMAL_ENDED_REASON_CODES.has(endedReason?.code)
  ) {
    return "text.tertiary";
  }
  const domain = endedReason?.domain;
  if (domain === CALL_FAILURE_DOMAIN.AGENT) return "status.danger.fg";
  if (
    domain === CALL_FAILURE_DOMAIN.CONNECTIVITY ||
    domain === CALL_FAILURE_DOMAIN.INFRASTRUCTURE ||
    domain === CALL_FAILURE_DOMAIN.ENVIRONMENT ||
    domain === CALL_FAILURE_DOMAIN.SIMULATOR ||
    domain === CALL_FAILURE_DOMAIN.GRADING
  ) {
    return "status.warning.fg";
  }
  return "text.tertiary";
}

export default function EndedReasonDivider({
  endedReason,
  verdict,
}: EndedReasonDividerProps) {
  if (!endedReason?.text) return null;
  const color = endedReasonToneColor(endedReason, verdict);
  const content = (
    <Stack direction="row" alignItems="center" spacing={0.5} sx={{ color }}>
      <Iconify icon="solar:end-call-linear" width={14} />
      <Typography sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}>
        {endedReason.text}
      </Typography>
    </Stack>
  );

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ pt: 1.5 }}
      data-testid="call-ended-reason"
    >
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
      {endedReason.code ? (
        <Tooltip
          arrow
          title={CALL_PLAYER_COPY.endedReasonTooltip(endedReason.code)}
        >
          <Box component="span" sx={{ display: "inline-flex" }}>
            {content}
          </Box>
        </Tooltip>
      ) : (
        content
      )}
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
    </Stack>
  );
}
