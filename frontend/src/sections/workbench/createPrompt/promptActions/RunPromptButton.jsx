import { Button } from "@mui/material";
import React from "react";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";

// Blur can commit a variable between mouse down and mouse up. Keep the
// trigger mounted, but leave its accessible name alone when there's no hint.
export function RunButtonTooltip({ title, children }) {
  const disabled = !title;
  return (
    <CustomTooltip
      show
      title={title || ""}
      arrow
      describeChild={disabled}
      disableHoverListener={disabled}
      disableFocusListener={disabled}
      disableTouchListener={disabled}
    >
      {children}
    </CustomTooltip>
  );
}

RunButtonTooltip.propTypes = {
  title: PropTypes.string,
  children: PropTypes.element.isRequired,
};

const RunPromptButton = ({ children, ...props }) => {
  return (
    <Button
      variant="contained"
      color="primary"
      size="small"
      sx={{ minWidth: "130px", whiteSpace: "nowrap" }}
      startIcon={
        <Iconify
          icon="solar:play-linear"
          width="14px"
          height="14px"
          sx={{
            cursor: "pointer",
            marginRight: "-4px",
          }}
        />
      }
      {...props}
    >
      {children}
    </Button>
  );
};

RunPromptButton.propTypes = {
  children: PropTypes.any,
};

export default RunPromptButton;
