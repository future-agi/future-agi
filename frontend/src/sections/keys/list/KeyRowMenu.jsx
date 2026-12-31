import { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Divider,
  IconButton,
  ListItemIcon,
  Menu,
  MenuItem,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import axios, { endpoints } from "src/utils/axios";
import { KEY_SWITCH_DENIED, switchLocked } from "../keys.constants";
import { isKeyExpired } from "../view/keyExpiry";

const ACTIONS = {
  disable: {
    item: "Disable",
    icon: "solar:forbidden-circle-linear",
    title: "Disable key?",
    content: (name) =>
      `Code that uses ${name} stops working until you re-enable it.`,
    confirm: "Disable key",
    color: "error",
    done: (name) => `${name} disabled`,
    send: (body) => axios.post(endpoints.keys.disablekey, body),
  },
  enable: {
    item: "Re-enable",
    icon: "solar:restart-linear",
    title: "Re-enable key?",
    content: (name) => `Code that uses ${name} works again.`,
    confirm: "Re-enable key",
    color: "primary",
    done: (name) => `${name} re-enabled`,
    send: (body) => axios.post(endpoints.keys.enableKey, body),
  },
  delete: {
    item: "Delete",
    icon: "solar:trash-bin-trash-linear",
    title: "Delete key?",
    content: (name) =>
      `Code that uses ${name} stops working. This can't be undone.`,
    confirm: "Delete key",
    color: "error",
    done: (name) => `${name} deleted`,
    send: (body) => axios.delete(endpoints.keys.deleteKey, { data: body }),
  },
};

const blockedReason = (row, action) => {
  if (row.type === "system") return "System keys can't be changed here.";
  if (switchLocked(row, action)) return KEY_SWITCH_DENIED;
  if (action === "enable" && isKeyExpired(row))
    return "Expired keys can't be re-enabled.";
  return "";
};

export default function KeyRowMenu({ row, onChanged }) {
  const [anchorEl, setAnchorEl] = useState(null);
  // Kept while the dialog closes, so its words don't change on the way out.
  const [action, setAction] = useState("delete");
  const [confirming, setConfirming] = useState(false);
  const { title, content, confirm, color } = ACTIONS[action];

  const { mutate, isPending } = useMutation({
    mutationFn: () => ACTIONS[action].send({ key_id: row.id }),
    onSuccess: () => {
      setConfirming(false);
      enqueueSnackbar(ACTIONS[action].done(row.key_name), {
        variant: "success",
      });
      onChanged();
    },
  });

  // The menu's arrow keys need MenuItem as its direct child, so the reason an
  // action is off hangs on what is inside the item.
  const renderItem = (id) => {
    const reason = blockedReason(row, id);
    const start = () => {
      setAnchorEl(null);
      setAction(id);
      setConfirming(true);
    };
    return (
      <MenuItem
        key={id}
        disabled={Boolean(reason)}
        onClick={reason ? undefined : start}
        sx={{ "&.Mui-disabled": { pointerEvents: "auto" } }}
      >
        <CustomTooltip
          describeChild
          show={Boolean(reason)}
          title={reason}
          placement="left"
        >
          <Box sx={{ display: "flex", alignItems: "center", width: 1 }}>
            <ListItemIcon>
              <Iconify icon={ACTIONS[id].icon} width={16} />
            </ListItemIcon>
            {ACTIONS[id].item}
          </Box>
        </CustomTooltip>
      </MenuItem>
    );
  };

  return (
    <>
      <IconButton
        size="small"
        aria-label={`Actions for ${row.key_name}`}
        aria-haspopup="menu"
        aria-expanded={anchorEl ? "true" : undefined}
        onClick={(event) => setAnchorEl(event.currentTarget)}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={anchorEl}
        open={Boolean(anchorEl)}
        onClose={() => setAnchorEl(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {renderItem(row.enabled === false ? "enable" : "disable")}
        <Divider />
        {renderItem("delete")}
      </Menu>
      <ConfirmDialog
        open={confirming}
        onClose={() => {
          if (!isPending) setConfirming(false);
        }}
        title={title}
        content={content(row.key_name)}
        closeDisabled={isPending}
        action={
          <LoadingButton
            size="small"
            variant="contained"
            color={color}
            loading={isPending}
            onClick={() => mutate()}
          >
            {confirm}
          </LoadingButton>
        }
      />
    </>
  );
}

KeyRowMenu.propTypes = {
  row: PropTypes.object.isRequired,
  onChanged: PropTypes.func.isRequired,
};
