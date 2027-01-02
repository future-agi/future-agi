import { IconButton, Stack } from "@mui/material";
import React from "react";
import SvgColor from "../../../../components/svg-color/svg-color";
import PropTypes from "prop-types";

export default function Actions({ onEditClick, onDeleteClick }) {
  return (
    <Stack direction={"row"} alignItems={"center"} gap={1} sx={{ flexShrink: 0 }}>
      <IconButton
        sx={{
          color: "text.primary",
          border: "1px solid",
          borderColor: "divider",
          padding: (theme) => theme.spacing(0.625),
        }}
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
        sx={{
          color: "text.primary",
          border: "1px solid",
          borderColor: "divider",
          padding: (theme) => theme.spacing(0.625),
        }}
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
