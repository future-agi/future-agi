import { Box, Button, IconButton, Stack, Tooltip } from "@mui/material";

import Iconify from "src/components/iconify";
import { CALL_PLAYER_COPY, LISTEN_LIVE_STATUS } from "../callPlayer.constants";
import type { ListenLive } from "./useListenLive";

const LISTEN_LIVE_EXPIRED_TOOLTIP =
  "Live listen link expired — refreshing availability";

export default function ListenLiveControls({ listen }: { listen: ListenLive }) {
  const {
    listenStatus,
    listenMuted,
    isListeningActive,
    canStartListenLive,
    isListenExpiredReason,
    toggleListenLive,
    toggleListenMute,
  } = listen;
  const isListenButtonEnabled = isListeningActive || canStartListenLive;

  const listenTooltipTitle = isListeningActive
    ? CALL_PLAYER_COPY.listenLiveTooltipActive
    : !canStartListenLive
      ? isListenExpiredReason
        ? LISTEN_LIVE_EXPIRED_TOOLTIP
        : CALL_PLAYER_COPY.listenLiveTooltipUnavailable
      : CALL_PLAYER_COPY.listenLiveTooltipEnabled;

  const listenButtonLabel =
    listenStatus === LISTEN_LIVE_STATUS.CONNECTING
      ? CALL_PLAYER_COPY.connectingListenLabel
      : listenStatus === LISTEN_LIVE_STATUS.LISTENING
        ? CALL_PLAYER_COPY.listeningLabel
        : CALL_PLAYER_COPY.listenLiveLabel;

  return (
    <Stack direction="row" alignItems="center" spacing={0.5}>
      <Tooltip arrow title={listenTooltipTitle}>
        <Box component="span" sx={{ display: "inline-flex" }}>
          <Button
            data-testid="call-listen-live-button"
            size="small"
            variant="contained"
            color={isListenButtonEnabled ? "primary" : "inherit"}
            disabled={!isListenButtonEnabled}
            onClick={toggleListenLive}
            startIcon={
              <Iconify
                icon={
                  isListeningActive
                    ? "solar:stop-bold"
                    : canStartListenLive
                      ? "solar:headphones-round-sound-bold"
                      : "solar:headphones-round-sound-linear"
                }
                width={15}
              />
            }
          >
            {listenButtonLabel}
          </Button>
        </Box>
      </Tooltip>
      {listenStatus === LISTEN_LIVE_STATUS.LISTENING && (
        <Tooltip
          arrow
          title={
            listenMuted
              ? CALL_PLAYER_COPY.unmuteListenLabel
              : CALL_PLAYER_COPY.muteListenLabel
          }
        >
          <IconButton
            data-testid="call-listen-mute-button"
            size="small"
            aria-label={
              listenMuted
                ? CALL_PLAYER_COPY.unmuteListenLabel
                : CALL_PLAYER_COPY.muteListenLabel
            }
            aria-pressed={listenMuted}
            onClick={toggleListenMute}
            sx={{
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Iconify
              icon={
                listenMuted
                  ? "solar:volume-cross-linear"
                  : "solar:volume-loud-linear"
              }
              width={16}
            />
          </IconButton>
        </Tooltip>
      )}
    </Stack>
  );
}
