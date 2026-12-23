import { useState } from "react";
import { Box, Collapse, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import type {
  LiveTurnToolCallApi,
  LiveTurnToolCallApiStatus,
} from "src/generated/api-contracts/api.schemas";
import {
  CALL_PLAYER_COPY,
  LIVE_TOOL_CALL_STATUS,
} from "../callPlayer.constants";

function toolStatusLabel(status: LiveTurnToolCallApiStatus) {
  if (status === LIVE_TOOL_CALL_STATUS.ERROR) {
    return CALL_PLAYER_COPY.toolStatusError;
  }
  if (status === LIVE_TOOL_CALL_STATUS.PENDING) {
    return CALL_PLAYER_COPY.toolStatusPending;
  }
  return CALL_PLAYER_COPY.toolStatusOk;
}

export default function InlineToolCallRow({
  toolCall,
}: {
  toolCall: LiveTurnToolCallApi;
}) {
  const [expanded, setExpanded] = useState(false);
  const status = toolCall?.status || LIVE_TOOL_CALL_STATUS.OK;
  const isError = status === LIVE_TOOL_CALL_STATUS.ERROR;
  const isPending = status === LIVE_TOOL_CALL_STATUS.PENDING;
  const hasDetails = Boolean(
    toolCall?.args_preview || toolCall?.result_preview,
  );

  const iconName = isError
    ? "solar:close-circle-bold"
    : isPending
      ? "solar:clock-circle-linear"
      : "solar:code-linear";

  const iconColor = isError
    ? "status.danger.fg"
    : isPending
      ? "status.info.fg"
      : "status.discovery.fg";

  return (
    <Box
      sx={{
        mt: 0.75,
        borderRadius: 1,
        border: "1px solid",
        borderColor: isError ? "status.danger.border" : "divider",
        bgcolor: isError ? "status.danger.bg" : "background.neutral",
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        role={hasDetails ? "button" : undefined}
        tabIndex={hasDetails ? 0 : undefined}
        aria-expanded={hasDetails ? expanded : undefined}
        onClick={() => {
          if (hasDetails) setExpanded((previous) => !previous);
        }}
        onKeyDown={(event) => {
          if (hasDetails && (event.key === "Enter" || event.key === " ")) {
            event.preventDefault();
            setExpanded((previous) => !previous);
          }
        }}
        sx={{
          px: 1,
          py: 0.5,
          cursor: hasDetails ? "pointer" : "default",
          "&:hover": hasDetails ? { bgcolor: "action.hover" } : undefined,
        }}
      >
        <Iconify
          icon={iconName}
          width={14}
          sx={{ color: iconColor, flexShrink: 0 }}
        />
        <Typography
          noWrap
          sx={{
            typography: "code_sm",
            fontWeight: 600,
            color: isError ? "status.danger.fg" : "text.primary",
            flex: 1,
            minWidth: 0,
          }}
        >
          {toolCall?.name || "tool"}
        </Typography>
        {typeof toolCall?.latency_ms === "number" &&
          Number.isFinite(toolCall.latency_ms) && (
            <Typography
              sx={{
                typography: "s3",
                fontVariantNumeric: "tabular-nums",
                color: "text.tertiary",
                flexShrink: 0,
              }}
            >
              {`${Math.round(toolCall.latency_ms)} ms`}
            </Typography>
          )}
        <Typography
          sx={{
            typography: "s3",
            fontWeight: 600,
            color: isError
              ? "status.danger.fg"
              : isPending
                ? "status.info.fg"
                : "text.tertiary",
            flexShrink: 0,
          }}
        >
          {toolStatusLabel(status)}
        </Typography>
        {hasDetails && (
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={13}
            sx={{ color: "text.tertiary", flexShrink: 0 }}
          />
        )}
      </Stack>
      {hasDetails && (
        <Collapse in={expanded}>
          <Stack
            spacing={0.5}
            sx={{
              px: 1,
              pb: 0.75,
              pt: 0.25,
              borderTop: "1px solid",
              borderColor: isError ? "status.danger.border" : "divider",
            }}
          >
            {toolCall?.args_preview && (
              <Box>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {CALL_PLAYER_COPY.toolArgsLabel}
                </Typography>
                <Typography
                  sx={{
                    typography: "code_sm",
                    color: "text.secondary",
                    wordBreak: "break-word",
                  }}
                >
                  {toolCall.args_preview}
                </Typography>
              </Box>
            )}
            {toolCall?.result_preview && (
              <Box>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {CALL_PLAYER_COPY.toolResultLabel}
                </Typography>
                <Typography
                  sx={{
                    typography: "code_sm",
                    color: isError ? "status.danger.fg" : "text.secondary",
                    wordBreak: "break-word",
                  }}
                >
                  {toolCall.result_preview}
                </Typography>
              </Box>
            )}
          </Stack>
        </Collapse>
      )}
    </Box>
  );
}
