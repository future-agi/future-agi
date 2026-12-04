import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { isTerminalLiveRunStatus } from "src/api/simulate-environments/liveRun.constants";
import { stopLiveLineOf } from "../../runStop";
import { LIVE_STAGE_TYPE } from "./stageRegistry.constants";
import { LIVE_RUN_COPY, formatProviderName } from "./liveRunView.constants";

function resolveSlot(slot, context) {
  return typeof slot === "function" ? slot(context) : slot;
}

export default function LiveRunBanners({
  run,
  isStalled = false,
  stalledSeconds = 0,
  pauseRetrySeconds = null,
  creditBanner = null,
  groupBarSlot = null,
  epochBarSlot = null,
  stopBannerSlot,
}) {
  if (!run) return null;

  const isTerminal = isTerminalLiveRunStatus(run.status);
  const groupBar = groupBarSlot
    ? resolveSlot(groupBarSlot, { group: run.group, run })
    : null;
  const epochBar = epochBarSlot
    ? resolveSlot(epochBarSlot, { epoch: run.epoch, run })
    : null;

  const isVoiceRun = run.agent?.type_stage === LIVE_STAGE_TYPE.CALL;
  const defaultStopLine = run.stop
    ? stopLiveLineOf(run.stop, { voice: isVoiceRun })
    : null;
  const stopBanner =
    stopBannerSlot !== undefined ? (
      resolveSlot(stopBannerSlot, { stop: run.stop, run })
    ) : defaultStopLine ? (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        role="status"
        data-testid="live-stop-banner"
        sx={{
          px: 1.75,
          py: 1,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.paper",
        }}
      >
        <Iconify
          icon="solar:stop-circle-linear"
          width={16}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {defaultStopLine}
        </Typography>
      </Stack>
    ) : null;

  const showPauseBanner = !isTerminal && Boolean(run.pause);
  const showStalledBanner = !isTerminal && isStalled && stalledSeconds > 0;
  const hasInsetBanners = Boolean(
    stopBanner || showPauseBanner || showStalledBanner,
  );

  if (!groupBar && !epochBar && !creditBanner && !hasInsetBanners) {
    return null;
  }

  return (
    <Box data-testid="live-run-banners" sx={{ flexShrink: 0 }}>
      {groupBar}
      {epochBar}
      {creditBanner}

      {hasInsetBanners && (
        <Stack
          spacing={1}
          sx={{
            px: 3,
            py: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          }}
        >
          {stopBanner}

          {showPauseBanner && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              role="status"
              data-testid="live-provider-pause-banner"
              sx={{
                px: 1.75,
                py: 1,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "8px",
                bgcolor: "background.paper",
              }}
            >
              <Iconify
                icon="solar:pause-circle-linear"
                width={16}
                sx={{ color: "status.warning.fg", flexShrink: 0 }}
              />
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {LIVE_RUN_COPY.banners.providerPauseLine({
                  provider: formatProviderName(run.pause.provider),
                  statusCode: run.pause.status_code,
                  retryAfterSeconds:
                    pauseRetrySeconds ??
                    Math.max(0, Math.round(run.pause.retry_after_s ?? 0)),
                })}
              </Typography>
            </Stack>
          )}

          {showStalledBanner && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              role="status"
              data-testid="live-stalled-banner"
              sx={{
                px: 1.75,
                py: 1,
                border: "1px solid",
                borderColor: "status.warning.border",
                borderRadius: "8px",
                bgcolor: "status.warning.bg",
              }}
            >
              <Iconify
                icon="solar:danger-triangle-linear"
                width={16}
                sx={{ color: "status.warning.fg", flexShrink: 0 }}
              />
              <Typography
                sx={{
                  typography: "s2",
                  fontWeight: 500,
                  color: "status.warning.fg",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {LIVE_RUN_COPY.banners.stalledLine(stalledSeconds)}
              </Typography>
            </Stack>
          )}
        </Stack>
      )}
    </Box>
  );
}

LiveRunBanners.propTypes = {
  run: PropTypes.shape({
    status: PropTypes.string,
    agent: PropTypes.shape({
      type_stage: PropTypes.string,
    }),
    pause: PropTypes.shape({
      provider: PropTypes.string,
      status_code: PropTypes.number,
      retry_after_s: PropTypes.number,
      since: PropTypes.string,
    }),
    stop: PropTypes.object,
    epoch: PropTypes.object,
    group: PropTypes.object,
  }),
  isStalled: PropTypes.bool,
  stalledSeconds: PropTypes.number,
  pauseRetrySeconds: PropTypes.number,
  creditBanner: PropTypes.node,
  groupBarSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  epochBarSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  stopBannerSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
};
