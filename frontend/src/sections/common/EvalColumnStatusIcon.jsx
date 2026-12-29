import { Box, Tooltip } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "src/components/iconify";
import { evalColumnStatusTitle } from "./evalColumnStatusTitle";

export const EvalColumnStatusIcon = ({
  col,
  defaultIcon = "material-symbols:check-circle-outline",
  defaultColor = "info.success",
}) => {
  const colStatus = (col?.status || "").toLowerCase();
  if (colStatus === "failed" || colStatus === "error") {
    const title = evalColumnStatusTitle("Failed", col?.metadata);
    return (
      <Tooltip title={title} arrow>
        <Box sx={{ display: "flex" }}>
          <Iconify
            icon="solar:danger-circle-linear"
            aria-label={title}
            sx={{ color: "error.main" }}
          />
        </Box>
      </Tooltip>
    );
  }
  if (colStatus === "partialcompleted" || colStatus === "partial_completed") {
    const title = evalColumnStatusTitle("Partially completed", col?.metadata);
    return (
      <Tooltip title={title} arrow>
        <Box sx={{ display: "flex" }}>
          <Iconify
            icon="solar:danger-triangle-linear"
            aria-label={title}
            sx={{ color: "warning.main" }}
          />
        </Box>
      </Tooltip>
    );
  }
  return <Iconify icon={defaultIcon} sx={{ color: defaultColor }} />;
};

EvalColumnStatusIcon.propTypes = {
  col: PropTypes.object,
  defaultIcon: PropTypes.string,
  defaultColor: PropTypes.string,
};

export default EvalColumnStatusIcon;
