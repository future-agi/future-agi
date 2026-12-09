import { Button, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";

const iconStyles = {
  height: "16px",
  width: "16px",
  color: "primary.main",
};

export default function ImportPromptBtn({ promptImportred, onClick }) {
  return (
    <Button
      onClick={onClick}
      size="small"
      sx={{
        border: "1px solid",
        borderColor: "primary.main",
        // Keeps the width of its label in the heading row on a phone; the
        // heading beside it wraps instead.
        flexShrink: 0,
        whiteSpace: "nowrap",
      }}
      startIcon={
        promptImportred ? (
          <Iconify icon="solar:minus-linear" sx={iconStyles} />
        ) : (
          <SvgColor
            sx={iconStyles}
            src={"/assets/icons/navbar/ic_prompt.svg"}
          />
        )
      }
    >
      <Typography
        variant="s2"
        color={"primary.main"}
        fontWeight={"fontWeightSemiBold"}
      >
        {promptImportred ? "Remove Prompt" : "Import prompt"}
      </Typography>
    </Button>
  );
}

ImportPromptBtn.propTypes = {
  promptImportred: PropTypes.bool,
  onClick: PropTypes.func,
};
