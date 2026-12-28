import React from "react";
import PropTypes from "prop-types";
import { Box, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { fmtMs } from "src/utils/utils";

const PIPELINE_STAGES = [
  { key: "endpointingLatencyAverage", label: "Endpointing" },
  { key: "transcriberLatencyAverage", label: "Transcriber" },
  { key: "modelLatencyAverage", label: "LLM" },
  { key: "voiceLatencyAverage", label: "Voice" },
];

const BreakdownTooltip = ({ data, totalMs }) => {
  const stages = PIPELINE_STAGES.filter(
    (s) => data?.[s.key] != null && Number.isFinite(Number(data[s.key])),
  ).map((s) => ({ ...s, value: Number(data[s.key]) }));

  if (!stages.length && !totalMs) return null;

  return (
    <Box sx={{ p: 0.5, minWidth: 180 }}>
      <Typography sx={{ fontSize: 11, fontWeight: 600, mb: 1 }}>
        Latency pipeline
      </Typography>
      {stages.map((s) => (
        <Box
          key={s.key}
          sx={{
            display: "flex",
            justifyContent: "space-between",
            py: 0.1,
            gap: 2,
          }}
        >
          <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
            {s.label}
          </Typography>
          <Typography
            sx={{
              fontSize: 11,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {fmtMs(s.value)}
          </Typography>
        </Box>
      ))}
      {stages.length > 0 && (
        <Box sx={{ borderTop: "1px solid rgba(255,255,255,0.15)", my: 0.75 }} />
      )}
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          py: 0.1,
          gap: 2,
        }}
      >
        <Typography sx={{ fontSize: 11, fontWeight: 600 }}>
          Avg total
        </Typography>
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {fmtMs(totalMs)}
        </Typography>
      </Box>
    </Box>
  );
};

BreakdownTooltip.propTypes = {
  data: PropTypes.object,
  totalMs: PropTypes.number,
};

const VoiceLatencyCell = (params) => {
  const data = params?.data;
  const totalMs =
    Number(data?.avg_agent_latency_ms) || Number(data?.turnLatencyAverage) || 0;

  const hasStages = PIPELINE_STAGES.some(
    (s) => data?.[s.key] != null && Number.isFinite(Number(data[s.key])),
  );

  if (!totalMs && !hasStages) {
    return (
      <Typography
        variant="body2"
        sx={{ fontSize: 11, color: "text.disabled", px: 2 }}
      >
        -
      </Typography>
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.5,
        px: 2,
        height: "100%",
      }}
    >
      <Typography
        variant="body2"
        sx={{
          fontSize: 11,
          fontVariantNumeric: "tabular-nums",
          whiteSpace: "nowrap",
        }}
      >
        {fmtMs(totalMs, { forceMs: true })}
      </Typography>
      {hasStages && (
        <Tooltip
          classes={{ tooltip: "ds-hovercard" }}
          title={<BreakdownTooltip data={data} totalMs={totalMs} />}
          arrow
          placement="bottom"
          slotProps={{
            tooltip: { sx: { maxWidth: 280 } },
          }}
        >
          <Box
            component="button"
            type="button"
            aria-label="Show latency breakdown"
            onMouseDown={(e) => e.stopPropagation()}
            onClick={(e) => e.stopPropagation()}
            sx={{
              border: 0,
              p: 0,
              background: "transparent",
              color: "inherit",
              display: "flex",
              cursor: "default",
              opacity: 0.4,
              "&:hover, &:focus-visible": { opacity: 1 },
            }}
          >
            <Iconify
              icon="solar:info-circle-linear"
              width={13}
              color="text.secondary"
            />
          </Box>
        </Tooltip>
      )}
    </Box>
  );
};

VoiceLatencyCell.propTypes = { data: PropTypes.object };

export default React.memo(VoiceLatencyCell);
