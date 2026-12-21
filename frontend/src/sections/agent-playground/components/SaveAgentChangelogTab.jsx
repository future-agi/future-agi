import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Collapse, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import StatusBadge from "src/components/status-badge";
import { fToNow } from "src/utils/format-time";
import { NODE_TYPE_CONFIG, NODE_TYPES } from "../utils/constants";
import { CHANGE_STATUS, CHANGE_STATUS_LABEL } from "../utils/saveAgentDiff";
import { mapApiTypeToNodeType } from "../utils/versionPayloadUtils";

const STATUS_ROLE = {
  [CHANGE_STATUS.CREATED]: "success",
  [CHANGE_STATUS.UPDATED]: "info",
  [CHANGE_STATUS.DELETED]: "danger",
  [CHANGE_STATUS.REROUTED]: "warning",
  [CHANGE_STATUS.UNCHANGED]: "neutral",
};

function nodeTypeConfig(entry) {
  const nodeType = mapApiTypeToNodeType({
    type: entry.type,
    node_template_name: entry.nodeTemplateName,
  });
  return NODE_TYPE_CONFIG[nodeType] || NODE_TYPE_CONFIG[NODE_TYPES.LLM_PROMPT];
}

function ChangelogRow({ entry }) {
  const [open, setOpen] = useState(false);
  const config = nodeTypeConfig(entry);
  const changes = entry.changes || [];
  const expandable = changes.length > 0;
  return (
    <Box
      data-testid={`save-changelog-row-${entry.name}`}
      data-status={entry.status}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.neutral",
        px: 1.5,
        py: 1.25,
      }}
    >
      <Stack direction="row" spacing={1.5} alignItems="center">
        <Box
          data-testid={`save-changelog-icon-${entry.name}`}
          data-node-type={config.id}
          sx={{
            width: 36,
            height: 36,
            borderRadius: 1,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            flexShrink: 0,
          }}
        >
          <SvgColor
            src={config.iconSrc}
            sx={{ width: 18, height: 18, color: config.color }}
          />
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Stack direction="row" spacing={1} alignItems="center">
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
          </Stack>
          {entry.description && entry.status !== CHANGE_STATUS.UNCHANGED ? (
            <Typography variant="body2" color="text.secondary" noWrap>
              {entry.description}
            </Typography>
          ) : null}
        </Box>
        {entry.occurredAt ? (
          <Typography
            variant="caption"
            color="text.secondary"
            title={`Version created ${fToNow(entry.occurredAt)}`}
            sx={{ flexShrink: 0 }}
          >
            {fToNow(entry.occurredAt)}
          </Typography>
        ) : null}
        {expandable ? (
          <IconButton
            size="small"
            aria-label={open ? "Hide changes" : "Show changes"}
            aria-expanded={open}
            onClick={() => setOpen((value) => !value)}
            data-testid={`save-changelog-toggle-${entry.name}`}
          >
            <Iconify
              icon={
                open
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={16}
            />
          </IconButton>
        ) : null}
      </Stack>
      {expandable ? (
        <Collapse in={open} unmountOnExit>
          <Box
            component="ul"
            data-testid={`save-changelog-changes-${entry.name}`}
            sx={{ m: 0, mt: 1, pl: 8, color: "text.secondary" }}
          >
            {changes.map((change) => (
              <Typography key={change} component="li" variant="body2">
                {change}
              </Typography>
            ))}
          </Box>
        </Collapse>
      ) : null}
    </Box>
  );
}

ChangelogRow.propTypes = {
  entry: PropTypes.shape({
    name: PropTypes.string.isRequired,
    type: PropTypes.string,
    nodeTemplateName: PropTypes.string,
    status: PropTypes.string.isRequired,
    description: PropTypes.string,
    changes: PropTypes.arrayOf(PropTypes.string),
    occurredAt: PropTypes.string,
  }).isRequired,
};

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
      sx={{ maxHeight: 440, overflowY: "auto", pr: 0.5 }}
    >
      {entries.map((entry) => (
        <ChangelogRow
          key={`${entry.status}-${entry.id || entry.name}`}
          entry={entry}
        />
      ))}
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
      changes: PropTypes.arrayOf(PropTypes.string),
      occurredAt: PropTypes.string,
    }),
  ),
};
