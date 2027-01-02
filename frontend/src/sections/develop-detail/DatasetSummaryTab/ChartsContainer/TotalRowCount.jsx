import { Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";

const TotalRowCount = ({ value, ...rest }) => {
  return value || value === 0 ? (
    <Typography
      fontSize={"11px"}
      lineHeight={"18px"}
      fontWeight={"fontWeightMedium"}
      {...rest}
    >
      &nbsp;(#{value})
    </Typography>
  ) : (
    <></>
  );
};

export default TotalRowCount;

TotalRowCount.propTypes = {
  value: PropTypes.number,
};
