import React from "react";
import PropTypes from "prop-types";
import { Box, useTheme } from "@mui/material";
import usePhone from "src/sections/common/ux/usePhone";

/**
 * The Data tab's toolbar row: the look-at controls on the left, the
 * action bar on the right. On a phone (< 640 px) the row wraps, so the
 * action bar takes its own line instead of pushing the page sideways.
 */
export default function DataToolbarRow({ children }) {
  const theme = useTheme();
  const phone = usePhone();
  return (
    <Box
      data-layout={phone ? "phone" : "wide"}
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        flexWrap: phone ? "wrap" : "nowrap",
        gap: theme.spacing(1.5),
        px: theme.spacing(1.5),
        mt: theme.spacing(1),
        minHeight: 40,
        minWidth: 0,
        ...(phone && {
          rowGap: theme.spacing(1),
          "& [data-action-bar]": { maxWidth: "100%" },
        }),
      }}
    >
      {children}
    </Box>
  );
}

DataToolbarRow.propTypes = { children: PropTypes.node };
