import React from "react";
import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import { VOCAB } from "src/sections/common/vocab";
import { standInTip } from "src/sections/common/Connect/connectCopy";

/**
 * The `Simulated` tag next to a stand-in button (S2), with the one wording
 * `Stands in for <the machine> sending results.` (L7c g1, the capability
 * contract c: no playback variant on progress lines).
 */
export function SimulatedTag({ event }) {
  return (
    <CustomTooltip show size="small" arrow title={standInTip(event)}>
      <Typography
        typography="s3"
        color="text.secondary"
        data-testid="simulated-tag"
        sx={{
          px: 0.75,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 0.5,
          flexShrink: 0,
        }}
      >
        {VOCAB.SIMULATED}
      </Typography>
    </CustomTooltip>
  );
}

SimulatedTag.propTypes = { event: PropTypes.string };
