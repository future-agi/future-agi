import React from "react";
import PropTypes from "prop-types";
import { Box, Typography, useMediaQuery, useTheme } from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import QuickFilter from "src/components/ComplexFilter/QuickFilterComponents/QuickFilter";
import labelKeepingDifference from "src/utils/labelKeepingDifference";

// The hover funnel (QuickFilter) is drawn inside the right end of the cell: a
// 24px button that sits 10px to 34px in from the edge. The name stops 40px
// short of the edge, so the funnel never covers the end of the name.
const FUNNEL_GUTTER = "40px";
const PHONE_LABEL_LIMIT = 32;

const NameCell = ({
  value,
  colDef,
  applyQuickFilters,
  quickFilterBelowDrawers,
  pageNames,
}) => {
  const theme = useTheme();
  const isPhone = useMediaQuery(theme.breakpoints.down("sm"));
  if (isPhone) {
    const fullName = typeof value === "string" ? value : undefined;
    const label =
      fullName !== undefined && Array.from(fullName).length > PHONE_LABEL_LIMIT
        ? labelKeepingDifference(fullName, pageNames, PHONE_LABEL_LIMIT)
        : value;
    return (
      <Typography
        variant="s1"
        sx={{
          color: "text.primary",
          boxSizing: "border-box",
          width: "100%",
          minHeight: 44,
          px: 1.5,
          py: 0.75,
          display: "flex",
          alignItems: "center",
        }}
      >
        <Box
          component="span"
          aria-hidden="true"
          title={fullName}
          sx={{
            display: "-webkit-box",
            WebkitBoxOrient: "vertical",
            WebkitLineClamp: 2,
            minWidth: 0,
            overflow: "hidden",
            overflowWrap: "anywhere",
            whiteSpace: "normal",
          }}
        >
          {label}
        </Box>
        <Box component="span" sx={visuallyHidden}>
          {value}
        </Box>
      </Typography>
    );
  }

  return (
    <QuickFilter
      belowDrawers={quickFilterBelowDrawers}
      onClick={() =>
        applyQuickFilters({
          col: colDef?.context?.sourceColumn,
          value,
          filterAnchor: {},
        })
      }
    >
      <Typography
        variant="body2"
        sx={{
          fontSize: 12,
          fontWeight: 400,
          color: "text.primary",
          overflow: "hidden",
          width: "100%",
          pl: 1.5,
          pr: FUNNEL_GUTTER,
          height: "100%",
          display: "flex",
          alignItems: "center",
        }}
      >
        {/* A flex container draws no ellipsis for its own text, so the name
            sits in a block that ends in "…" like the Input/Output cells. */}
        <Box
          component="span"
          title={typeof value === "string" ? value : undefined}
          sx={{
            display: "block",
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {value}
        </Box>
      </Typography>
    </QuickFilter>
  );
};

NameCell.propTypes = {
  value: PropTypes.any,
  colDef: PropTypes.object,
  data: PropTypes.object,
  applyQuickFilters: PropTypes.func,
  quickFilterBelowDrawers: PropTypes.bool,
  pageNames: PropTypes.arrayOf(PropTypes.string),
};

export default React.memo(NameCell);
