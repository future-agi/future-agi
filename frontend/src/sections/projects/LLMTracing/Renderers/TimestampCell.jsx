import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Typography, Tooltip } from "@mui/material";
import { formatDistanceToNow, parseISO } from "date-fns";
import {
  formatTraceTimestampParts,
  getDisplayTimeZone,
} from "src/utils/format-time";

// Rendered inside the tooltip, so "3 minutes ago" is worked out when the
// tooltip opens, not when the row was first drawn.
const RelativeTime = ({ date }) =>
  formatDistanceToNow(date, { addSuffix: true });

RelativeTime.propTypes = {
  date: PropTypes.instanceOf(Date).isRequired,
};

// On a phone the row only has room for a narrow column, so `compact` stacks
// the date above the time and zone instead of cutting the zone off.
const TimestampCell = ({ value, compact = false }) => {
  const stamp = useMemo(() => {
    if (!value) return null;
    try {
      const date =
        typeof value === "string" ? parseISO(value) : new Date(value);
      if (isNaN(date.getTime())) return null;
      const { day, clock } = formatTraceTimestampParts(
        date,
        getDisplayTimeZone(),
      );
      return {
        date,
        iso: date.toISOString(),
        day,
        clock,
        text: `${day} ${clock}`,
      };
    } catch {
      return null;
    }
  }, [value]);

  if (!stamp) {
    return (
      <Typography
        variant="body2"
        sx={{ fontSize: 12, color: "text.secondary", px: 1.5 }}
      >
        -
      </Typography>
    );
  }

  return (
    <Box
      sx={{
        width: "100%",
        height: "100%",
        px: compact ? 1 : 1.5,
        display: "flex",
        alignItems: "center",
        justifyContent: "flex-end",
        minWidth: 0,
      }}
    >
      <Tooltip
        title={
          <>
            <Box component="span" sx={{ display: "block" }}>
              <RelativeTime date={stamp.date} />
            </Box>
            <Box
              component="span"
              sx={{ display: "block", fontVariantNumeric: "tabular-nums" }}
            >
              {stamp.iso}
            </Box>
          </>
        }
        describeChild
        arrow
        placement="top"
      >
        <Typography
          component="time"
          dateTime={stamp.iso}
          tabIndex={0}
          variant="body2"
          sx={{
            fontSize: 12,
            color: "text.secondary",
            cursor: "default",
            minWidth: 0,
            ...(compact
              ? {
                  display: "flex",
                  flexDirection: "column",
                  alignItems: "flex-end",
                  textAlign: "right",
                  lineHeight: "16px",
                }
              : {
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }),
            borderRadius: "2px",
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "primary.main",
              outlineOffset: 2,
            },
          }}
        >
          {compact ? (
            <>
              <Box component="span" sx={{ whiteSpace: "nowrap" }}>
                {stamp.day}
              </Box>
              {/* Wraps before the zone rather than cutting it off. */}
              <Box component="span">{stamp.clock}</Box>
            </>
          ) : (
            stamp.text
          )}
        </Typography>
      </Tooltip>
    </Box>
  );
};

TimestampCell.propTypes = {
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  compact: PropTypes.bool,
};

export default React.memo(TimestampCell);
