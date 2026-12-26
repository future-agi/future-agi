import type { Ref } from "react";
import { Box, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { CALL_PLAYER_COPY, LIVE_TURN_ROLE } from "../callPlayer.constants";
import { formatCallTime } from "../callTimeline";
import type { CallTurn } from "./callPlayer.types";
import InlineToolCallRow from "./InlineToolCallRow";

interface TranscriptBubbleProps {
  turn: CallTurn;
  speakerName: string;
  highlighted: boolean;
  bubbleRef: Ref<HTMLDivElement>;
}

export default function TranscriptBubble({
  turn,
  speakerName,
  highlighted,
  bubbleRef,
}: TranscriptBubbleProps) {
  const isAgent = turn.role === LIVE_TURN_ROLE.AGENT;
  const isWorker = turn.role === LIVE_TURN_ROLE.WORKER;
  const isSystem = turn.role === LIVE_TURN_ROLE.SYSTEM;
  const alignRight = isAgent || isWorker;

  return (
    <Stack
      ref={bubbleRef}
      direction="row"
      data-testid={`call-transcript-turn-${turn.turn}`}
      sx={{
        justifyContent: isSystem
          ? "center"
          : alignRight
            ? "flex-end"
            : "flex-start",
      }}
    >
      <Box
        sx={{
          maxWidth: isSystem ? "88%" : "78%",
          px: 1.75,
          py: 1.125,
          borderRadius: 1,
          border: isSystem ? "1px dashed" : "1px solid",
          borderColor:
            turn.hasError || highlighted
              ? turn.hasError
                ? "status.danger.border"
                : "border.selected"
              : alignRight
                ? "status.discovery.border"
                : "divider",
          bgcolor: isSystem
            ? "background.neutral"
            : alignRight
              ? "status.discovery.bg"
              : "background.paper",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          flexWrap="wrap"
          sx={{ mb: 0.375 }}
        >
          <Typography
            sx={{
              typography: "s3",
              fontWeight: 600,
              color: alignRight ? "status.discovery.fg" : "text.secondary",
            }}
          >
            {speakerName}
          </Typography>
          <Typography
            sx={{
              typography: "s3",
              fontVariantNumeric: "tabular-nums",
              color: "text.tertiary",
            }}
          >
            {formatCallTime(turn.start)}
          </Typography>
          {turn.interrupted && (
            <Typography
              component="span"
              sx={{
                typography: "s3",
                fontWeight: 600,
                color: "status.warning.fg",
                bgcolor: "status.warning.bg",
                px: 0.75,
                borderRadius: 1,
              }}
            >
              {CALL_PLAYER_COPY.interruptedBadge}
            </Typography>
          )}
          {turn.truncated && (
            <Typography
              component="span"
              sx={{
                typography: "s3",
                color: "text.tertiary",
                bgcolor: "background.neutral",
                px: 0.75,
                borderRadius: 1,
              }}
            >
              {CALL_PLAYER_COPY.truncatedBadge}
            </Typography>
          )}
        </Stack>

        {turn.handoff && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            sx={{ mb: 0.5, color: "status.discovery.fg" }}
          >
            <Iconify icon="solar:transfer-horizontal-linear" width={13} />
            <Typography
              sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}
            >
              {CALL_PLAYER_COPY.handoffMarkerLabel(
                turn.handoff.from,
                turn.handoff.to,
              )}
            </Typography>
          </Stack>
        )}

        <Typography
          sx={{
            typography: "s1",
            color: isSystem ? "text.secondary" : "text.primary",
            fontStyle: isSystem ? "italic" : "normal",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          {turn.text}
        </Typography>

        {turn.toolCalls.length > 0 && (
          <Box>
            {turn.toolCalls.map((toolCall, toolIndex) => (
              <InlineToolCallRow
                key={toolCall?.id || `${turn.id}-tool-${toolIndex}`}
                toolCall={toolCall}
              />
            ))}
          </Box>
        )}
      </Box>
    </Stack>
  );
}
