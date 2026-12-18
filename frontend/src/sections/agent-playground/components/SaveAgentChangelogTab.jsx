import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import SvgColor from "src/components/svg-color";
import StatusBadge from "src/components/status-badge";
import { fToNow } from "src/utils/format-time";
import { NODE_TYPE_CONFIG, NODE_TYPES } from "../utils/constants";
import { CHANGE_STATUS, CHANGE_STATUS_LABEL } from "../utils/saveAgentDiff";

const STATUS_ROLE = {
  [CHANGE_STATUS.CREATED]: "success",
  [CHANGE_STATUS.UPDATED]: "info",
  [CHANGE_STATUS.DELETED]: "danger",
  [CHANGE_STATUS.REROUTED]: "warning",
  [CHANGE_STATUS.UNCHANGED]: "neutral",
};

function nodeIconSrc(type) {
  if (type === NODE_TYPES.AGENT || type === "subgraph") {
    return NODE_TYPE_CONFIG[NODE_TYPES.AGENT].iconSrc;
  }
  return NODE_TYPE_CONFIG[NODE_TYPES.LLM_PROMPT].iconSrc;
}

export default function SaveAgentChangelogTab({ entries = [] }) {
  if (entries.length === 0) {
    return (
      <Typography
        variant="body2"
        color="text.secondary"
        data-testid="save-changelog-empty"
      >
        This version has no nodes.
      </Typography>
    );
  }

  return (
    <Stack
      spacing={1.5}
      data-testid="save-changelog-list"
      sx={{ maxHeight: 320, overflowY: "auto", pr: 0.5 }}
    >
      {entries.map((entry) => {
        const timeLabel = entry.occurredAt
          ? `Version created ${fToNow(entry.occurredAt)}`
          : "";
        return (
          <Stack
            key={`${entry.status}-${entry.id || entry.name}`}
            direction="row"
            spacing={1.5}
            alignItems="flex-start"
            data-testid={`save-changelog-row-${entry.name}`}
            data-status={entry.status}
          >
            <Box
              sx={{
                width: 32,
                height: 32,
                borderRadius: 1,
                bgcolor: "action.hover",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                flexShrink: 0,
              }}
            >
              <SvgColor
                src={nodeIconSrc(entry.type)}
                sx={{ width: 18, height: 18 }}
              />
            </Box>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Stack
                direction="row"
                spacing={1}
                alignItems="center"
                flexWrap="wrap"
              >
                <Typography variant="subtitle2" noWrap>
                  {entry.name}
                </Typography>
                <StatusBadge
                  size="sm"
                  variant="badge"
                  dot={false}
                  role={STATUS_ROLE[entry.status] || "neutral"}
                  label={CHANGE_STATUS_LABEL[entry.status] || entry.status}
                  data-testid={`save-changelog-badge-${entry.name}`}
                />
                {timeLabel ? (
                  <Typography variant="caption" color="text.secondary">
                    {timeLabel}
                  </Typography>
                ) : null}
              </Stack>
              {entry.description ? (
                <Typography variant="caption" color="text.secondary">
                  {entry.description}
                </Typography>
              ) : null}
            </Box>
          </Stack>
        );
      })}
    </Stack>
  );
}

SaveAgentChangelogTab.propTypes = {
  entries: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string.isRequired,
      type: PropTypes.string,
      status: PropTypes.string.isRequired,
      description: PropTypes.string,
      occurredAt: PropTypes.string,
    }),
  ),
};
