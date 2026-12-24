import React from "react";
import PropTypes from "prop-types";
import { Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { EXPERIMENT_TAB_VIEW_COPY as COPY } from "./experimentTabView";

/** The line that leads from the experiments list to the runs view, or back. */
export default function ExperimentTabViewLine({ back = false, onClick, sx }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      columnGap={1}
      rowGap={0.5}
      sx={{ flexShrink: 0, ...sx }}
    >
      <Button
        size="small"
        variant="outlined"
        onClick={onClick}
        startIcon={
          <Iconify
            icon={
              back ? "solar:alt-arrow-left-linear" : "solar:chart-square-linear"
            }
            width={14}
          />
        }
      >
        {back ? COPY.back : COPY.open}
      </Button>
      <Typography typography="s2" color="text.secondary">
        {back ? COPY.backLine : COPY.openLine}
      </Typography>
    </Stack>
  );
}

ExperimentTabViewLine.propTypes = {
  back: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
  sx: PropTypes.object,
};
