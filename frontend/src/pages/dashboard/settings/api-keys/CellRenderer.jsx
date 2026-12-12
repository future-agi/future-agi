import {
  Avatar,
  Box,
  Button,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useId, useState } from "react";
import stringAvatar from "src/utils/stringAvatar";
import SvgColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { useMutation } from "@tanstack/react-query";
import { LoadingButton } from "@mui/lab";
import { fDate } from "src/utils/format-time";
import { isKeyExpired, parseExpiry } from "src/sections/keys/view/keyExpiry";
import CustomTooltip from "src/components/tooltip";
import {
  KEY_SWITCH_DENIED,
  switchLocked,
} from "src/sections/keys/keys.constants";

const allMenuItems = [
  {
    title: "Disable Key",
    icon: "solar:forbidden-circle-linear",
    iconColor: "status.danger.fg",
    titleColor: "status.danger.fg",
    iconType: "iconify",
    actionType: "disable",
    effect:
      "Its API key and secret key will stop working. You can re-enable the key later.",
    pastTense: "disabled",
  },
  {
    title: "Re-enable key",
    icon: "/assets/icons/re_enable.svg",
    iconColor: "text.disabled",
    titleColor: "text.primary",
    iconType: "svg",
    actionType: "enable",
    effect: "Its API key and secret key will work again.",
    pastTense: "re-enabled",
  },
  {
    title: "Delete Key",
    icon: "/assets/icons/ic_delete.svg",
    iconColor: "status.danger.fg",
    titleColor: "status.danger.fg",
    iconType: "svg",
    actionType: "delete",
    effect:
      "Code that uses its API key and secret key will stop working. This can't be undone.",
    pastTense: "deleted",
  },
];

const getKeyName = (data) => data?.key_name || data?.keyName || "this key";

const ActionMenu = (props) => {
  const data = props.data;
  const keyName = getKeyName(data);
  const buttonId = useId();
  const menuId = `${buttonId}-menu`;

  const [anchorEl, setAnchorEl] = useState(null);
  const [menuItems, setMenuItems] = useState([...allMenuItems]);
  const open = Boolean(anchorEl);
  const [openConfirmation, setOpenConfirmation] = useState(null);

  const handleClick = (event) => {
    event.stopPropagation();
    setAnchorEl(event.currentTarget);
    setMenuItems(
      allMenuItems.filter(({ actionType }) => {
        if (actionType === "enable")
          return !data.enabled && !isKeyExpired(data);
        if (actionType === "disable") return data.enabled;
        return true;
      }),
    );
  };

  const handleClose = () => {
    setAnchorEl(null);
  };

  // The menu closes as its action's confirmation opens, so it does not stay
  // open behind the dialog.
  const handleMenuItemClick = (action) => {
    handleClose();
    setOpenConfirmation(action);
  };
  const handledialogClose = () => {
    setOpenConfirmation(null);
    handleClose();
  };

  const { mutate: handleMutate, isPending: loading } = useMutation({
    /**
     *
     * @param {Object} variable
     * @returns
     */
    mutationFn: (variable) => {
      const payload = { key_id: data.id };
      if (variable?.action == "disable") {
        return axios.post(endpoints.keys.disablekey, payload);
      } else if (variable?.action == "delete") {
        return axios.delete(endpoints.keys.deleteKey, {
          data: payload,
        });
      } else {
        return axios.post(endpoints.keys.enableKey, payload);
      }
    },
    onSuccess: (_data, variable) => {
      props?.api?.refreshServerSide?.({ purge: true }); // hard refresh the table
      handledialogClose();
      enqueueSnackbar(variable?.successMessage, {
        variant: "success",
      });
    },
  });

  return (
    <>
      <Box
        sx={{
          display: "flex",
          gap: 1,
          alignItems: "center",
          height: "100%",
        }}
      >
        <Button
          id={buttonId}
          size="small"
          variant="outlined"
          color="inherit"
          aria-label={`Actions for ${keyName}`}
          aria-haspopup="menu"
          aria-controls={open ? menuId : undefined}
          aria-expanded={open ? "true" : undefined}
          onClick={handleClick}
          startIcon={
            <SvgColor
              width={16}
              sx={{ color: "text.disabled" }}
              src="/assets/icons/action_buttons/ic_configure.svg"
            />
          }
          endIcon={
            <Iconify
              icon={`fluent:chevron-${open ? "up" : "down"}-16-filled`}
              width="18px"
              height="18px"
              color="text.disabled"
            />
          }
          sx={{ borderColor: "divider" }}
        >
          {props.showLabel ? "Actions" : null}
        </Button>
      </Box>

      <Menu
        anchorEl={anchorEl}
        open={open}
        onClose={handleClose}
        MenuListProps={{
          id: menuId,
          "aria-labelledby": buttonId,
        }}
        anchorOrigin={{
          vertical: "bottom",
          horizontal: "right",
        }}
        transformOrigin={{
          vertical: "top",
          horizontal: "right",
        }}
        PaperProps={{
          sx: {
            width: 240,
            borderRadius: "8px",
            padding: 1.5,
            mt: 0.2,
          },
        }}
      >
        {menuItems.map((item) => (
          <CustomTooltip
            key={item.actionType}
            show={switchLocked(data, item.actionType)}
            title={KEY_SWITCH_DENIED}
            placement="left"
            size="small"
            arrow
          >
            <Box>
              <MenuItem
                onClick={() => handleMenuItemClick(item)}
                disabled={switchLocked(data, item.actionType)}
                sx={{
                  py: 0.5,
                  "&:hover": {
                    bgcolor: "action.hover",
                    "& .MuiTypography-root": {},
                  },
                }}
              >
                <ListItemIcon sx={{ minWidth: 30, mr: 0 }}>
                  {item.iconType === "svg" && (
                    <SvgColor
                      src={item.icon}
                      sx={{ width: 16, height: 16, color: item.iconColor }}
                    />
                  )}
                  {item.iconType === "iconify" && (
                    <Iconify
                      icon={item.icon}
                      width="16px"
                      height="16px"
                      color={item.iconColor}
                    />
                  )}
                </ListItemIcon>
                <ListItemText
                  primary={item.title}
                  primaryTypographyProps={{
                    variant: "body2",
                    color: item.titleColor,
                  }}
                />
              </MenuItem>
            </Box>
          </CustomTooltip>
        ))}
      </Menu>
      {openConfirmation && (
        <ConfirmDialog
          fullWidth
          content={
            <Box>
              <Typography typography="s1" fontWeight="fontWeightRegular">
                Key: <strong>{keyName}</strong>
              </Typography>
              <Typography typography="s1" fontWeight="fontWeightRegular">
                {openConfirmation.actionType === "disable" && isKeyExpired(data)
                  ? "The key has expired and can't be re-enabled."
                  : openConfirmation.effect}
              </Typography>
            </Box>
          }
          action={
            <LoadingButton
              loading={loading}
              size="small"
              variant="contained"
              color={
                openConfirmation.actionType === "enable" ? "primary" : "error"
              }
              onClick={() =>
                handleMutate({
                  action: openConfirmation.actionType,
                  successMessage: `${keyName} has been ${openConfirmation.pastTense}`,
                })
              }
              sx={
                openConfirmation.actionType === "delete"
                  ? { color: "common.white" }
                  : undefined
              }
              startIcon={
                openConfirmation.actionType === "delete" ? (
                  <SvgColor
                    src="/assets/icons/ic_delete.svg"
                    sx={{
                      color: (theme) => theme.palette.background.paper,
                      mb: 0.25,
                    }}
                  />
                ) : undefined
              }
            >
              {openConfirmation.title}
            </LoadingButton>
          }
          open
          onClose={handledialogClose}
          title={`${openConfirmation.title}?`}
        />
      )}
    </>
  );
};

ActionMenu.propTypes = {
  value: PropTypes.string,
  data: PropTypes.object,
  api: PropTypes.object,
  showLabel: PropTypes.bool,
};

const CellRenderer = (props) => {
  const { value } = props;
  const columnKey = props?.column?.colDef?.field || "";

  if (columnKey === "createdBy" || columnKey === "created_by") {
    if (!props?.value?.length) {
      return "-";
    }
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          height: "100%",
          gap: (theme) => theme.spacing(0.5),
        }}
      >
        <Avatar
          variant="rounded"
          {...stringAvatar(props?.value)}
          sx={{
            width: (theme) => theme.spacing(3),
            height: (theme) => theme.spacing(3),
          }}
        />
        <Typography typography="s2" fontWeight={"fontWeightRegular"}>
          {props?.value}
        </Typography>
      </Box>
    );
  }

  if (columnKey === "id") {
    return <ActionMenu {...props} />;
  }

  if (columnKey === "expires_at") {
    const expiresAt = parseExpiry(value);
    return (
      <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
        <Typography component="span" noWrap typography="s2">
          {expiresAt ? fDate(expiresAt) : "No expiry date"}
        </Typography>
      </Box>
    );
  }

  if (columnKey === "keyName" || columnKey === "key_name") {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          height: "100%",
          minWidth: 0,
          width: "100%",
        }}
      >
        <OverflowTooltip title={value}>
          <Typography
            component="span"
            noWrap
            typography="s2"
            sx={{ minWidth: 0, flex: "0 1 auto" }}
          >
            {value}
          </Typography>
        </OverflowTooltip>
      </Box>
    );
  }

  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      {value}
    </Box>
  );
};

export default CellRenderer;

CellRenderer.propTypes = {
  value: PropTypes.string,
  column: PropTypes.object,
  data: PropTypes.object,
  showLabel: PropTypes.bool,
};
