import {
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
} from "@mui/material";
import Iconify from "src/components/iconify";

export interface OrganiseMenuProps {
  anchorEl: HTMLElement | null;
  onClose: () => void;
  onTag?: () => void;
  onValidate?: () => void;
  validateBlockedReason?: string;
  onSuite?: () => void;
  onArchive?: () => void;
  onPromote?: () => void;
}

export default function OrganiseMenu({
  anchorEl,
  onClose,
  onTag,
  onValidate,
  validateBlockedReason,
  onSuite,
  onArchive,
  onPromote,
}: OrganiseMenuProps) {
  const open = Boolean(anchorEl);
  const runAndClose = (callback?: () => void) => () => {
    onClose();
    callback?.();
  };

  return (
    <Menu
      open={open}
      anchorEl={anchorEl}
      onClose={onClose}
      transitionDuration={0}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      slotProps={{
        paper: {
          sx: {
            minWidth: 164,
            p: 0.5,
            bgcolor: (theme) =>
              theme.palette.mode === "dark"
                ? theme.palette.grey[900]
                : theme.palette.common.white,
            backgroundImage: "none",
            backdropFilter: "none",
            WebkitBackdropFilter: "none",
            "& .MuiMenuItem-root": {
              minHeight: 27,
              px: 1,
              py: 0.5,
              borderRadius: "4px",
              typography: "s2",
            },
            "& .MuiMenuItem-root .MuiListItemIcon-root": {
              minWidth: 24,
              mr: 0,
            },
          },
        },
      }}
    >
      {onSuite && (
        <MenuItem onClick={runAndClose(onSuite)}>
          <ListItemIcon>
            <Iconify icon="solar:folder-linear" width={14} />
          </ListItemIcon>
          <ListItemText primary="Add to suite…" />
        </MenuItem>
      )}

      {onTag && (
        <MenuItem onClick={runAndClose(onTag)}>
          <ListItemIcon>
            <Iconify icon="solar:tag-linear" width={14} />
          </ListItemIcon>
          <ListItemText primary="Tag…" />
        </MenuItem>
      )}

      {onValidate && (
        <MenuItem
          aria-label="Validate"
          disabled={Boolean(validateBlockedReason)}
          onClick={runAndClose(onValidate)}
        >
          <ListItemIcon>
            <Iconify icon="solar:check-circle-linear" width={14} />
          </ListItemIcon>
          <ListItemText
            primary="Validate"
            secondary={validateBlockedReason || undefined}
            secondaryTypographyProps={
              validateBlockedReason
                ? { noWrap: true, sx: { maxWidth: 220 } }
                : undefined
            }
          />
        </MenuItem>
      )}

      {onPromote && (
        <MenuItem onClick={runAndClose(onPromote)}>
          <ListItemIcon>
            <Iconify icon="solar:lock-keyhole-minimalistic-linear" width={14} />
          </ListItemIcon>
          <ListItemText primary="Promote to regression" />
        </MenuItem>
      )}

      {onArchive && (
        <MenuItem onClick={runAndClose(onArchive)}>
          <ListItemIcon>
            <Iconify icon="solar:archive-linear" width={14} />
          </ListItemIcon>
          <ListItemText primary="Archive" />
        </MenuItem>
      )}
    </Menu>
  );
}
