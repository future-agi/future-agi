import PropTypes from "prop-types";
import { Box } from "@mui/material";

export const KeyCap = ({ children, sx }) => (
  <Box
    component="kbd"
    sx={{
      display: "inline-flex",
      alignItems: "center",
      justifyContent: "center",
      minWidth: 22,
      height: 22,
      px: 0.75,
      border: "1px solid",
      borderColor: "divider",
      borderBottomWidth: 2,
      borderRadius: 0.5,
      bgcolor: "background.neutral",
      typography: "s2",
      fontFamily: "inherit",
      fontWeight: 500,
      color: "text.primary",
      whiteSpace: "nowrap",
      ...sx,
    }}
  >
    {children}
  </Box>
);

KeyCap.propTypes = { children: PropTypes.node, sx: PropTypes.object };

export default KeyCap;
