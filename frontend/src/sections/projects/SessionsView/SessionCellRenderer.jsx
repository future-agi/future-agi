import { Box, Typography } from "@mui/material";
import React from "react";
import Iconify from "src/components/iconify";
import { parseISO, format, isValid } from "date-fns";
import SvgColor from "src/components/svg-color";
import CustomJsonViewer, {
  RenderJSONString,
} from "src/components/custom-json-viewer/CustomJsonViewer";
import { isJson } from "src/components/traceDetailDrawer/DrawerRightRenderer/getSpanData";
import CustomTooltip from "src/components/tooltip";
import { isSideUnavailable } from "src/components/traceDetailDrawer/contentUnavailable";
import ContentUnavailableChip from "src/components/traceDetailDrawer/ContentUnavailableChip";
import { formatDuration } from "src/utils/format-time";
import { formatCost } from "../LLMTracing/formatters";
import ObservedUsageValue from "../LLMTracing/Renderers/ObservedUsageValue";

const SHOW_TOOLTIPS = ["first_message", "last_message"];

// Column headers sit at the start of their 200px column, so values sit there
// too. Pinned to the column end, a value fell past the grid's right edge
// whenever its header was still on screen (Duration at 1024px wide).
const VALUE_JUSTIFY = "flex-start";

const formatDate = (date) => {
  if (!date) return "-";

  // Truncate to milliseconds if microseconds are present
  let sanitizedDate = date;
  if (typeof date === "string") {
    sanitizedDate = date.replace(/\.(\d{3})\d+/, ".$1");
  }

  try {
    const parsedDate = parseISO(sanitizedDate);
    if (!isValid(parsedDate)) return "-";

    return format(parsedDate, "yyyy/MM/dd, HH:mm:ss");
  } catch (e) {
    return "-";
  }
};

/** "2h 26m", "28m 23s"; under a minute to the tenth, "12.5s", and under a
 * second to the millisecond. */
const durationText = (value) => {
  if (value == null) return "-";
  const seconds = Number(value);
  if (!Number.isFinite(seconds)) return `${value}s`;
  const short = Number(seconds.toFixed(seconds < 1 ? 3 : 1));
  if (short < 60) return `${short}s`;
  if (seconds < 60) return "1m";
  return formatDuration(
    seconds < 3600 ? Math.floor(seconds) : seconds - (seconds % 60),
  );
};

/** A cost to three digits below a dollar and to the cent above; the whole
 * amount is on hover. */
const shortCost = (value) => {
  if (typeof value !== "number" || !Number.isFinite(value))
    return formatCost(value);
  return formatCost(
    Number(Math.abs(value) < 1 ? value.toPrecision(3) : value.toFixed(2)),
  );
};

const SessionCellRenderer = (params) => {
  const { column, value, data } = params;
  const colId = column?.colId;
  // The first / last message text is only the stored preview when the row
  // lists this column's own side in `content_unavailable`.
  const messageUnavailable =
    SHOW_TOOLTIPS.includes(colId) && isSideUnavailable(data, colId);

  const renderValue = (fromCell) => {
    if (
      data?.capture_coverage?.coverage_unknown &&
      (colId === "total_cost" || colId === "total_tokens")
    ) {
      return (
        <ObservedUsageValue
          coverage={data.capture_coverage}
          value={
            colId === "total_cost"
              ? Number.isFinite(value)
                ? formatCost(value)
                : "Unknown"
              : `${Number(value ?? 0).toLocaleString()} tokens`
          }
        />
      );
    }
    // Pass/Fail eval columns (Resolution): 100 → Pass, 0 → Fail.
    if (params.passFail && value != null && value !== "") {
      const n = Number(value);
      const label =
        n >= 100 ? "Pass" : n <= 0 ? "Fail" : `${Math.round(n)}% pass`;
      const pass = n >= 100;
      return (
        <Box
          component="span"
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            typography: "s2",
            fontWeight: 500,
            color: pass
              ? "success.main"
              : n <= 0
                ? "error.main"
                : "text.primary",
          }}
        >
          <Iconify
            icon={
              pass ? "solar:check-circle-linear" : "solar:close-circle-linear"
            }
            width={13}
          />
          {label}
        </Box>
      );
    }
    // session_id column — prefer user-defined name (TraceSession.name) over UUID
    if (colId === "session_id") {
      const displayValue = data?.session_name || value;
      return (
        <Box
          sx={{
            color: "text.primary",
            fontWeight: "fontWeightMedium",
            cursor: "pointer",
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {displayValue}
        </Box>
      );
    }

    // start_time / end_time columns → formatted date
    if (colId === "start_time" || colId === "end_time") {
      return (
        <Box display={"flex"} justifyContent={VALUE_JUSTIFY}>
          {formatDate(value)}
        </Box>
      );
    }

    // duration column
    if (colId === "duration") {
      return (
        <Box display="flex" alignItems="center" justifyContent={VALUE_JUSTIFY}>
          <Iconify
            icon="solar:clock-circle-linear"
            width={13}
            marginRight="7px"
            sx={{ flexShrink: 0 }}
          />
          {durationText(value)}
        </Box>
      );
    }

    if (colId === "user_phone_number") {
      return (
        <Box display="flex" alignItems="center" justifyContent={"flex-start"}>
          {value}
        </Box>
      );
    }

    // Format display only; the grid keeps the numeric value for sort/filter.
    if (colId === "total_cost") {
      return (
        <Box display="flex" alignItems="center" justifyContent={VALUE_JUSTIFY}>
          {fromCell ? shortCost(value) : formatCost(value)}
        </Box>
      );
    }
    if (colId === "total_tokens") {
      return (
        <Box
          display="flex"
          alignItems="center"
          justifyContent={VALUE_JUSTIFY}
          gap={1}
        >
          <SvgColor
            src="/assets/icons/ic_tokens.svg"
            color="text.primary"
            sx={{ width: 14, height: 14, flexShrink: 0 }}
          />
          {value}
        </Box>
      );
    }

    if (colId === "total_traces_count") {
      return (
        <Box
          display="flex"
          alignItems="center"
          justifyContent={VALUE_JUSTIFY}
          gap={1}
        >
          {value}
        </Box>
      );
    }

    // fallback for other columns
    return (
      <Box
        sx={{
          height: "100%",
          width: "100%",
        }}
      >
        {value ? (
          typeof value === "object" ? (
            fromCell ? (
              <RenderJSONString val={value} />
            ) : (
              <CustomJsonViewer
                object={isJson(value) ? JSON.parse(value) : value}
              />
            )
          ) : (
            value
          )
        ) : (
          <Typography
            sx={{
              display: "flex",
              justifyContent: "center",
              alignItems: "center",
              height: "100%",
              width: "100%",
            }}
          >
            {" "}
            -
          </Typography>
        )}
      </Box>
    );
  };

  return (
    <CustomTooltip
      show={
        SHOW_TOOLTIPS.includes(colId) ||
        (colId === "total_cost" && shortCost(value) !== formatCost(value))
      }
      title={
        <Box sx={{ maxHeight: 200, minWidth: "200px", overflowY: "auto" }}>
          {messageUnavailable && (
            <Box sx={{ mb: 1 }}>
              <ContentUnavailableChip sides={[colId]} subject="session" />
            </Box>
          )}
          {renderValue()}
        </Box>
      }
    >
      <Box
        sx={{
          width: "100%",
          height: "100%",
          display: "flex",
          justifyContent: VALUE_JUSTIFY,
          ...(messageUnavailable && { alignItems: "center", gap: 0.5 }),
        }}
        className="session-cell-text"
      >
        {messageUnavailable && (
          // The text div gets its inset from clean-data-table.css
          // (`.session-cell-text > div`); this span matches that inset so the
          // chip sits right before the text, and stays above it for hover.
          <Box
            component="span"
            sx={{
              display: "inline-flex",
              flexShrink: 0,
              pl: "14px",
              mr: "-14px",
              position: "relative",
              zIndex: 1,
              ".cell-wrap &": {
                alignSelf: "flex-start",
                pt: "8px",
                pl: "12px",
                mr: "-12px",
              },
            }}
          >
            <ContentUnavailableChip sides={[colId]} subject="session" compact />
          </Box>
        )}
        {renderValue(true)}
      </Box>
    </CustomTooltip>
  );
};

export default SessionCellRenderer;
