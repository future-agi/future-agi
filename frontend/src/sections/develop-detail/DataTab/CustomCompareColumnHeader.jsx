import { Box, IconButton, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useRef } from "react";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import { getUniqueColorPalette } from "src/utils/utils";

export const CustomCompareColumnHeader = (props) => {
  const { displayName, showColumnMenu, col, hideMenu, head, index } = props;
  const refButton = useRef(null);

  const onMenuClicked = () => {
    showColumnMenu(refButton?.current);
  };

  const iconStyle = {
    color: "text.secondary",
  };

  const renderIcon = () => {
    if (props?.isGrouped) {
      const color = getUniqueColorPalette(index);

      return (
        <Box
          sx={{
            color: color.tagForeground,
            backgroundColor: color.tagBackground,
            borderRadius: "4px",
            height: "24px",
            width: "24px",
            mr: 1,
            ml: -1,
            display: "flex",
            justifyContent: "center",
            alignItems: "center",
          }}
        >
          <Typography sx={{ fontSize: "11px", fontWeight: 500 }}>
            {head}
          </Typography>
        </Box>
      );
    } else if (col?.origin_type === "run_prompt") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_run_prompt.svg`}
          sx={{ width: 18, height: 18, color: "info.main" }}
        />
      );
    } else if (col?.origin_type === "evaluation") {
      return (
        <Iconify
          icon="solar:check-circle-linear"
          sx={{ color: "info.success" }}
        />
      );
    } else if (
      col?.origin_type === "optimisation" ||
      col?.origin_type === "optimisation_evaluation"
    ) {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_optimize.svg`}
          sx={{ width: 18, height: 18, color: "primary.main" }}
        />
      );
    } else if (col?.origin_type === "annotation_label") {
      return <Iconify icon="solar:pen-linear" sx={iconStyle} />;
    } else if (col?.data_type === "text") {
      return <Iconify icon="solar:notes-linear" sx={iconStyle} />;
    } else if (col?.data_type === "array") {
      return <Iconify icon="solar:brackets-linear" sx={iconStyle} />;
    } else if (col?.data_type === "integer") {
      return <Iconify icon="solar:hashtag-linear" sx={iconStyle} />;
    } else if (col?.data_type === "float") {
      return <Iconify icon="solar:hashtag-linear" sx={iconStyle} />;
    } else if (col?.data_type === "boolean") {
      return (
        <Iconify icon="solar:settings-minimalistic-linear" sx={iconStyle} />
      );
    } else if (col?.data_type === "datetime") {
      return <Iconify icon="solar:calendar-linear" sx={iconStyle} />;
    } else if (col?.data_type === "json") {
      return <Iconify icon="solar:braces-linear" sx={iconStyle} />;
    } else if (col?.data_type === "image") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_image.svg`}
          sx={{ width: 18, height: 18, color: "text.secondary" }}
        />
      );
    } else if (col?.data_type === "audio") {
      return (
        <SvgColor
          src={`/assets/icons/action_buttons/ic_audio.svg`}
          sx={{ width: 18, height: 18, color: "text.secondary" }}
        />
      );
    }
  };

  return (
    <Box
      id="bla"
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        width: "100%",
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
        {renderIcon()}
        <Typography fontWeight={600} fontSize="11px" color={"text.secondary"}>
          {displayName}
        </Typography>
      </Box>
      {!hideMenu && (
        <IconButton size="small" ref={refButton} onClick={onMenuClicked}>
          <Iconify icon="solar:menu-dots-vertical-linear" />
        </IconButton>
      )}
    </Box>
  );
};

CustomCompareColumnHeader.propTypes = {
  displayName: PropTypes.string.isRequired,
  showColumnMenu: PropTypes.func,
  col: PropTypes.object,
  hideMenu: PropTypes.bool,
  isGrouped: PropTypes.bool,
  head: PropTypes.string,
  index: PropTypes.number,
};

export default CustomCompareColumnHeader;
