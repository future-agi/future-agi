import { Fragment, useState } from "react";
import PropTypes from "prop-types";
import { Button, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  DEFAULT_VISIBLE_STOP_HISTORY,
  LIVE_STOP_COPY,
  RUN_STOP_PROP_TYPE,
  RUN_STOP_STATUS,
  formatStopHistoryEntry,
} from "./liveStop.constants";

const entryColorForStatus = (stopStatus) => {
  if (stopStatus === RUN_STOP_STATUS.CLEANUP_FAILED) {
    return "status.danger.fg";
  }
  if (stopStatus === RUN_STOP_STATUS.UNCONFIRMED) {
    return "status.warning.fg";
  }
  return "text.secondary";
};

export default function RunStopHistoryLine({
  stops = [],
  maxVisible = DEFAULT_VISIBLE_STOP_HISTORY,
  sx,
}) {
  const [expanded, setExpanded] = useState(false);

  if (!Array.isArray(stops) || stops.length === 0) return null;

  const entries = stops.map((stopItem, index) =>
    formatStopHistoryEntry(stopItem, index),
  );
  const visibleEntries = expanded ? entries : entries.slice(0, maxVisible);
  const hiddenCount = Math.max(0, entries.length - maxVisible);
  const prefix =
    entries.length === 1
      ? LIVE_STOP_COPY.historySinglePrefix
      : LIVE_STOP_COPY.historyMultiplePrefix(entries.length);

  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={0.75}
      role="region"
      aria-label={LIVE_STOP_COPY.historyAriaLabel}
      data-testid="run-stop-history-line"
      sx={{
        flexShrink: 0,
        ...sx,
      }}
    >
      <Iconify
        icon="solar:history-linear"
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Typography
        component="span"
        sx={{
          typography: "s3",
          fontWeight: 500,
          color: "text.secondary",
          flexShrink: 0,
        }}
      >
        {prefix}
      </Typography>
      {visibleEntries.map((entry) => {
        const textNode = (
          <Typography
            component="span"
            data-testid="run-stop-history-item"
            data-stop-status={entry.status || undefined}
            sx={{
              typography: "s3",
              color: entryColorForStatus(entry.status),
            }}
          >
            {entry.text}
          </Typography>
        );

        return (
          <Fragment key={entry.key}>
            <Typography
              component="span"
              aria-hidden="true"
              sx={{ typography: "s3", color: "text.disabled" }}
            >
              ·
            </Typography>
            {entry.tip ? (
              <Tooltip arrow title={entry.tip}>
                {textNode}
              </Tooltip>
            ) : (
              textNode
            )}
          </Fragment>
        );
      })}
      {hiddenCount > 0 && (
        <Button
          size="small"
          variant="text"
          onClick={() => setExpanded((previous) => !previous)}
          sx={{ minWidth: 0, px: 0.5, py: 0 }}
        >
          {expanded
            ? LIVE_STOP_COPY.historyShowFewer
            : LIVE_STOP_COPY.historyShowEarlier(hiddenCount)}
        </Button>
      )}
    </Stack>
  );
}

RunStopHistoryLine.propTypes = {
  stops: PropTypes.arrayOf(RUN_STOP_PROP_TYPE),
  maxVisible: PropTypes.number,
  sx: PropTypes.object,
};
