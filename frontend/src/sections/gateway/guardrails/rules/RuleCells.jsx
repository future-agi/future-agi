import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

// The rule's name only, as the design system's row title (12/500, default
// text colour), centred on the row. Its id is not content: the rule's drawer
// offers it behind Copy reference, once, instead of a button on every row.
export function RuleCell({ data }) {
  return (
    <Box
      sx={{
        minWidth: 0,
        height: "100%",
        display: "flex",
        alignItems: "center",
      }}
    >
      <Typography
        typography="s1"
        fontWeight="fontWeightMedium"
        color="text.primary"
        noWrap
      >
        {data.label}
      </Typography>
    </Box>
  );
}
RuleCell.propTypes = { data: PropTypes.object.isRequired };
