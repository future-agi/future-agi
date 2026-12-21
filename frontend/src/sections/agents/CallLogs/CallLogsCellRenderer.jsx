import { Box, Typography } from "@mui/material";
import { format, isValid } from "date-fns";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "src/components/iconify";
import { CallLogsStatus } from "./CallLogsStatus";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import ContentUnavailableChip from "src/components/traceDetailDrawer/ContentUnavailableChip";
import { knownUnavailableSides } from "src/components/traceDetailDrawer/contentUnavailable";

const CallLogsCellRenderer = (props) => {
  const value = props?.value ?? "";
  const columnId = props?.column?.colId;
  const rowData = props?.data;
  const createdAt = rowData?.created_at ? new Date(rowData.created_at) : null;
  const formattedDate =
    createdAt && isValid(createdAt)
      ? format(createdAt, "MM/dd/yyyy, hh:mmaaa")
      : rowData?.created_at?.split("T")[0] ?? "-";

  // Bypass the outer flex wrapper for id/phone columns — match the IPOPCell
  // structure (a single `.ipop-cell` div directly in the AG cell) so the
  // text truncates at the column boundary instead of extending past it.
  if (
    columnId === "call_id" ||
    columnId === "assistant_phone_number" ||
    columnId === "phone_number"
  ) {
    return (
      <CustomTooltip size="small" show={!!value} arrow title={value}>
        <Box className="ipop-cell" sx={{ px: 1.5, color: "text.secondary" }}>
          {value || "-"}
        </Box>
      </CustomTooltip>
    );
  }

  let content;

  if (columnId === "call_summary") {
    const dateText = (
      <Typography variant="caption" color="text.primary">
        {formattedDate}
      </Typography>
    );
    // The voice list sets `content_unavailable` when a root's full input or
    // output could not be read; mark that call next to its date.
    const contentUnavailable =
      knownUnavailableSides(rowData?.content_unavailable).length > 0;
    content = contentUnavailable ? (
      <Box display="flex" flexDirection="row" alignItems="center" gap={0.5}>
        {dateText}
        <ContentUnavailableChip
          sides={rowData.content_unavailable}
          subject="call"
          compact
          previewShown={false}
        />
      </Box>
    ) : (
      dateText
    );
  } else if (columnId === "customer_name") {
    content = (
      <Typography variant="body2" fontWeight="500" noWrap>
        <CustomTooltip show={true} arrow title={value}>
          {value || "-"}
        </CustomTooltip>
      </Typography>
    );
  } else if (columnId === "duration_seconds") {
    const totalSeconds = Number(value) || 0;
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;

    const formatted = `${minutes}:${seconds.toString().padStart(2, "0")}`;

    content = (
      <Box display="flex" flexDirection="row" alignItems="center" gap={0.5}>
        <Iconify
          icon="solar:clock-circle-linear"
          width={13}
          height={13}
          sx={{ mb: 0.2, color: "text.primary" }}
        />
        <Typography typography="s1">{formatted}</Typography>
      </Box>
    );
  } else if (columnId === "status") {
    content = <CallLogsStatus value={value} />;
  } else if (columnId === "started_at") {
    const started = rowData?.started_at ? new Date(rowData.started_at) : null;
    const fmtStarted =
      started && isValid(started)
        ? format(started, "MMM dd, yyyy HH:mm:ss")
        : "-";
    content = (
      <Typography
        variant="body2"
        sx={{ fontSize: 11, color: "text.secondary" }}
      >
        {fmtStarted}
      </Typography>
    );
  } else if (columnId === "call_type") {
    const typeColorMap = {
      inbound: "info",
      outbound: "discovery",
    };
    const palette = typeColorMap[(value || "").toLowerCase()];
    content = value ? (
      <Typography
        sx={{
          fontSize: 11,
          fontWeight: 400,
          color: palette ? `status.${palette}.fg` : "text.secondary",
          textTransform: "capitalize",
        }}
      >
        {value}
      </Typography>
    ) : (
      "-"
    );
  } else if (columnId === "ended_reason") {
    const reasonColorMap = {
      "customer-ended-call": "success",
      "customer-did-not-answer": "warning",
      "assistant-ended-call": "info",
      "silence-timed-out": "danger",
      "max-duration-reached": "warning",
      "exceeded-max-duration": "warning",
      error: "danger",
    };
    const key = (value || "").toLowerCase();
    const reasonPalette =
      reasonColorMap[key] ||
      Object.entries(reasonColorMap).find(([k]) => key.startsWith(k))?.[1];
    const shortLabel = value
      ? value.length > 20
        ? value.slice(0, 18) + "..."
        : value
      : "-";
    content = value ? (
      <CustomTooltip show={value.length > 20} arrow title={value}>
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 400,
            color: reasonPalette
              ? `status.${reasonPalette}.fg`
              : "text.secondary",
            whiteSpace: "nowrap",
          }}
        >
          {shortLabel}
        </Typography>
      </CustomTooltip>
    ) : (
      "-"
    );
  } else if (columnId === "response_time_ms") {
    const ms = Number(value) || 0;
    const formatted = ms
      ? ms < 1000
        ? `${Math.round(ms)}ms`
        : `${(ms / 1000).toFixed(1)}s`
      : "-";
    content = (
      <Typography
        variant="body2"
        sx={{ fontSize: 11, fontVariantNumeric: "tabular-nums" }}
      >
        {formatted}
      </Typography>
    );
  } else if (columnId === "turn_count") {
    const n = value != null && value !== "" ? Number(value) : NaN;
    content = (
      <Typography
        variant="body2"
        sx={{ fontSize: 11, fontVariantNumeric: "tabular-nums" }}
      >
        {Number.isFinite(n) ? String(n) : "-"}
      </Typography>
    );
  } else if (columnId === "agent_talk_percentage") {
    const n = value != null && value !== "" ? Number(value) : NaN;
    content = (
      <Typography
        variant="body2"
        sx={{ fontSize: 11, fontVariantNumeric: "tabular-nums" }}
      >
        {Number.isFinite(n) ? `${n}%` : "-"}
      </Typography>
    );
  } else if (columnId === "avg_agent_latency_ms") {
    const ms = value != null && value !== "" ? Number(value) : NaN;
    const formatted = Number.isFinite(ms)
      ? ms < 1000
        ? `${Math.round(ms)}ms`
        : `${(ms / 1000).toFixed(2)}s`
      : "-";
    content = (
      <Typography
        variant="body2"
        sx={{ fontSize: 11, fontVariantNumeric: "tabular-nums" }}
      >
        {formatted}
      </Typography>
    );
  } else if (columnId === "user_wpm" || columnId === "bot_wpm") {
    const n = value != null && value !== "" ? Number(value) : NaN;
    content = (
      <Typography
        variant="body2"
        sx={{ fontSize: 11, fontVariantNumeric: "tabular-nums" }}
      >
        {Number.isFinite(n) ? String(Math.round(n)) : "-"}
      </Typography>
    );
  } else if (
    columnId === "user_interruption_count" ||
    columnId === "ai_interruption_count"
  ) {
    const n = value != null && value !== "" ? Number(value) : NaN;
    const hasInterrupts = Number.isFinite(n) && n > 0;
    content = (
      <Typography
        variant="body2"
        sx={{
          fontSize: 11,
          color: hasInterrupts ? "status.warning.fg" : "text.primary",
          fontWeight: hasInterrupts ? 600 : 400,
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {Number.isFinite(n) ? String(n) : "-"}
      </Typography>
    );
  } else if (!value) {
    content = "-";
  } else if (columnId === "overall_score") {
    content = <span>{value}/10</span>;
  } else {
    content = <span>{value}</span>;
  }

  return (
    <Box
      sx={{
        px: 1.5,
        py: 0.5,
        display: "flex",
        alignItems: "center",
        height: "100%",
      }}
    >
      {content}
    </Box>
  );
};

CallLogsCellRenderer.propTypes = {
  value: PropTypes.any,
  data: PropTypes.object,
  node: PropTypes.object,
  column: PropTypes.object,
  api: PropTypes.object,
  colDef: PropTypes.object,
};

export default CallLogsCellRenderer;
