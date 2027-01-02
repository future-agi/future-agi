import { Box, Button, IconButton, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "../iconify";
import CustomTooltip from "../tooltip";
import ModelHoverState from "./ModelHoverState";
import ProviderLogo from "src/components/provider-logo";

const ModelButtonField = ({
  isModalContainer = false,
  disabledHover = false,
  openDropdown = false,
  value = "",
  modelDetail = {},
  hoverPlacement = "bottom",
  disabledClick = false,
  setOpenDropdown,
  buttonIcon,
  buttonTitle = "Select Model",
  onClick,
}) => {
  const hasSelectedValue = typeof value === "string" && value.length > 0;
  const tooltipModelName =
    (typeof value === "string" && value) || modelDetail?.model_name || "";
  const logoModel =
    modelDetail && typeof modelDetail === "object" && !Array.isArray(modelDetail)
      ? { ...modelDetail, model_name: modelDetail.model_name || value }
      : value;

  const leadingIcon = hasSelectedValue ? (
    <ProviderLogo model={logoModel} size={16} />
  ) : (
    buttonIcon || (
      <Iconify
        icon="solar:graph-linear"
        width={14}
        sx={{ cursor: disabledClick ? "default" : "pointer", color: "text.primary", flexShrink: 0 }}
      />
    )
  );

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        minWidth: 0,
        ...(isModalContainer && {
          width: "100%",
        }),
      }}
    >
      <CustomTooltip
        card
        show={!disabledHover && !openDropdown && Boolean(tooltipModelName)}
        title={<ModelHoverState modelName={tooltipModelName} />}
        placement={hoverPlacement}
        enterDelay={300}
        enterNextDelay={300}
        sx={{
          "& .MuiTooltip-tooltip": {
            padding: 0,
            width: "400px",
          },
        }}
      >
        {isModalContainer ? (
          <Box
            role="button"
            tabIndex={disabledClick ? -1 : 0}
            aria-disabled={disabledClick || undefined}
            aria-haspopup="menu"
            aria-expanded={openDropdown}
            onClick={() => {
              if (!disabledClick) {
                setOpenDropdown(true);
                onClick?.();
              }
            }}
            onKeyDown={(e) => {
              if (
                !disabledClick &&
                (e.key === "Enter" || e.key === " ")
              ) {
                e.preventDefault();
                setOpenDropdown(true);
                onClick?.();
              }
            }}
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              flex: 1,
              minWidth: 0,
              pl: 1.5,
              pr: 0.5,
              cursor: disabledClick ? "default" : "pointer",
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "primary.main",
                outlineOffset: 1,
                borderRadius: "4px",
              },
            }}
          >
            {leadingIcon}
            <Typography
              typography="s1"
              fontWeight="fontWeightMedium"
              color="text.primary"
              noWrap
              sx={{
                flex: 1,
                minWidth: 0,
                textAlign: "left",
              }}
            >
              {hasSelectedValue ? value : buttonTitle}
            </Typography>
          </Box>
        ) : (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            aria-disabled={disabledClick || undefined}
            onClick={() => {
              if (!disabledClick) {
                setOpenDropdown(true);
                onClick?.();
              }
            }}
            startIcon={leadingIcon}
            sx={{
              backgroundColor: "background.paper",
              borderColor: "divider",
              minWidth: 0,
              cursor: disabledClick ? "default" : "pointer",
            }}
          >
            <Typography
              typography="s3"
              fontWeight="fontWeightMedium"
              color="text.primary"
              noWrap
            >
              {hasSelectedValue ? value : buttonTitle}
            </Typography>
          </Button>
        )}
      </CustomTooltip>

      {isModalContainer && (
        <IconButton
          size="small"
          disabled={disabledClick}
          aria-label={openDropdown ? "Close model list" : "Choose a model"}
          onClick={() => {
            if (!disabledClick) {
              setOpenDropdown(!openDropdown);
              if (!openDropdown) onClick?.();
            }
          }}
        >
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={14}
            sx={{
              color: "text.secondary",
              transform: openDropdown ? "rotate(180deg)" : "none",
              transition: "transform 0.15s ease",
            }}
          />
        </IconButton>
      )}
    </Box>
  );
};

export default ModelButtonField;

ModelButtonField.propTypes = {
  isModalContainer: PropTypes.bool,
  disabledHover: PropTypes.bool,
  openDropdown: PropTypes.bool,
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.array]),
  modelDetail: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
  hoverPlacement: PropTypes.string,
  disabledClick: PropTypes.bool,
  setOpenDropdown: PropTypes.func.isRequired,
  buttonIcon: PropTypes.node,
  buttonTitle: PropTypes.string.isRequired,
  onClick: PropTypes.func,
};
