import React from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import CustomTooltip from "src/components/tooltip";

/**
 * One chart in the experiments metric strip. It is the shared panel
 * (`Section variant="panel"`), not a hand-built card: the title sits in the
 * panel header, and the note and the close button sit in its actions. A
 * string note is secondary text; a control such as the latency toggle is
 * passed as a node. EL#25: the title never truncates; the note gives way
 * first and shows in full on hover.
 */
export default function ExperimentChartPanel({
  title,
  note,
  onClose,
  summary,
  children,
}) {
  let noteNode = note;
  if (note && typeof note === "string") {
    noteNode = (
      <CustomTooltip
        show
        title={note}
        size="small"
        placement="top"
        arrow
        enterDelay={400}
      >
        <Typography
          typography="s3"
          color="text.secondary"
          noWrap
          sx={{ minWidth: 0, maxWidth: 180 }}
        >
          {note}
        </Typography>
      </CustomTooltip>
    );
  }
  return (
    <Section
      variant="panel"
      title={title}
      fillBody
      actions={
        <Stack
          direction="row"
          alignItems="center"
          gap={0.5}
          sx={{ minWidth: 0 }}
        >
          {noteNode}
          <CustomTooltip
            show
            title="Hide this chart"
            size="small"
            placement="top"
            arrow
          >
            <IconButton
              size="small"
              onClick={onClose}
              aria-label={`Hide ${title}`}
              sx={{ mr: -0.75 }}
            >
              <Iconify icon="solar:close-linear" width={14} />
            </IconButton>
          </CustomTooltip>
        </Stack>
      }
      sx={{ minHeight: 188, display: "flex", flexDirection: "column" }}
    >
      {summary}
      <Box sx={{ flex: 1, minHeight: 0, mt: 0.25 }}>{children}</Box>
    </Section>
  );
}

ExperimentChartPanel.propTypes = {
  title: PropTypes.string.isRequired,
  note: PropTypes.node,
  onClose: PropTypes.func,
  summary: PropTypes.node,
  children: PropTypes.node,
};
