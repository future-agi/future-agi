// Canvas-node chrome shared by BaseNode and nodeKit's GenericNode.
import React, { forwardRef } from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, IconButton } from "@mui/material";
import SvgColor from "src/components/svg-color";
import CustomTooltip from "src/components/tooltip";

/** Animated dashed border while the node runs. */
export function RunningBorder({ color }) {
  return (
    <svg
      width="100%"
      height="100%"
      style={{
        position: "absolute",
        top: 0,
        left: 0,
        pointerEvents: "none",
      }}
    >
      <rect
        x="0.75"
        y="0.75"
        width="calc(100% - 1.5px)"
        height="calc(100% - 1.5px)"
        rx="4"
        fill="none"
        stroke={color}
        strokeWidth="1.5"
        strokeDasharray="8 4"
        strokeDashoffset="0"
        style={{
          animation: "dash-around 2s linear infinite",
        }}
      />
    </svg>
  );
}

RunningBorder.propTypes = { color: PropTypes.string };

/** The hover delete button at the card's right edge. */
export function NodeDeleteButton({ label, onClick, top = "50%" }) {
  return (
    <CustomTooltip
      show
      title="Delete node"
      size="small"
      arrow
      placement="bottom"
    >
      <Box
        component="span"
        sx={{
          position: "absolute",
          right: 4,
          top,
          transform: "translateY(-50%)",
          display: "inline-flex",
        }}
      >
        <IconButton
          className="node-delete-btn"
          aria-label={`Delete canvas node: ${label}`}
          sx={{
            color: "status.danger.fg",
            bgcolor: "background.paper",
            border: "1px solid",
            borderColor: "status.danger.solid",
            p: 0.5,
            "&:hover": {
              bgcolor: "status.danger.bg",
            },
          }}
          onClick={onClick}
        >
          <SvgColor
            src="/assets/icons/ic_delete.svg"
            sx={{
              width: 16,
              height: 16,
            }}
          />
        </IconButton>
      </Box>
    </CustomTooltip>
  );
}

NodeDeleteButton.propTypes = {
  label: PropTypes.string,
  onClick: PropTypes.func,
  top: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
};

/** The "+" button that adds a node after this one. */
export const NodeAddButton = forwardRef(function NodeAddButton(
  { onClick, right, dimmed },
  ref,
) {
  return (
    <ButtonBase
      component="div"
      ref={ref}
      onClick={onClick}
      sx={{
        position: "absolute",
        right,
        top: "50%",
        transform: "translateY(-50%)",
        width: 24,
        height: 24,
        borderRadius: "50%",
        border: "1px solid",
        borderColor: "status.info.solid",
        backgroundColor: "background.paper",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        transition: "all 0.2s",
        "&:hover": {
          borderColor: "status.info.solid",
          borderStyle: "solid",
          bgcolor: "action.hover",
        },
        opacity: dimmed ? 0.6 : 1,
        pointerEvents: dimmed ? "none" : "auto",
        zIndex: 30,
      }}
    >
      <SvgColor
        src="/assets/icons/ic_add.svg"
        sx={{
          width: 20,
          height: 20,
          bgcolor: "status.info.solid",
        }}
      />
    </ButtonBase>
  );
});

NodeAddButton.propTypes = {
  onClick: PropTypes.func,
  right: PropTypes.number,
  dimmed: PropTypes.bool,
};
