import { Chip, Stack, Tooltip } from "@mui/material";

import type { SimulateRunV3LiveWebMetricsApi } from "src/generated/api-contracts/api.schemas";

function formatLiveWebRate(value: unknown): string | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  const pct = value > 1 ? value : value * 100;
  return `${Math.round(pct)}%`;
}

export default function LiveWebMetricsStrip({
  metrics: liveWebMetrics,
}: {
  metrics?: SimulateRunV3LiveWebMetricsApi | null;
}) {
  const measuredPassRate = formatLiveWebRate(
    liveWebMetrics?.measured_pass_rate,
  );
  const botChallengeRate = formatLiveWebRate(
    liveWebMetrics?.bot_challenge_rate,
  );
  if (measuredPassRate == null && botChallengeRate == null) return null;

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      data-testid="live-web-metrics-strip"
    >
      {measuredPassRate != null && (
        <Tooltip
          arrow
          title="Pass rate across measured live-web episodes, excluding bot challenges and provider errors."
        >
          <Chip
            size="small"
            variant="outlined"
            color="default"
            data-testid="live-web-measured-pass-rate"
            label={`Measured pass rate: ${measuredPassRate}`}
          />
        </Tooltip>
      )}
      {botChallengeRate != null && (
        <Tooltip
          arrow
          title="Share of live-web episodes blocked by an external bot challenge and marked unmeasured."
        >
          <Chip
            size="small"
            variant="outlined"
            color={
              Number(liveWebMetrics?.bot_challenge_rate) > 0
                ? "warning"
                : "default"
            }
            data-testid="live-web-bot-challenge-rate"
            label={`Bot challenge rate: ${botChallengeRate}`}
          />
        </Tooltip>
      )}
    </Stack>
  );
}
