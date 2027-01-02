import { IconButton, Stack } from "@mui/material";
import React from "react";
import SvgColor from "../../../../components/svg-color/svg-color";
import PropTypes from "prop-types";

const actionButtonSx = {
  color: "text.primary",
  border: "1px solid",
  borderColor: "divider",
  height: "28px",
  width: "28px",
  p: 0,
};

export default function Actions({ onEditClick, onDeleteClick }) {
  return (
    <Stack direction={"row"} alignItems={"center"} gap={1} sx={{ flexShrink: 0 }}>
      <IconButton
        sx={actionButtonSx}
        onClick={onEditClick}
        aria-label="Edit key"
      >
        <SvgColor
          // @ts-ignore
          src="/assets/icons/ic_edit.svg"
          sx={{
            height: "16px",
            width: "16px",
          }}
        />
      </IconButton>
      <IconButton
        sx={actionButtonSx}
        onClick={onDeleteClick}
        aria-label="Delete key"
      >
        <SvgColor
          // @ts-ignore
          src="/assets/icons/ic_delete.svg"
          sx={{
            height: "16px",
            width: "16px",
          }}
        />
      </IconButton>
    </Stack>
  );
}

Actions.propTypes = {
  onEditClick: PropTypes.func,
  onDeleteClick: PropTypes.func,
  isDeletingApiKey: PropTypes.bool,
};
