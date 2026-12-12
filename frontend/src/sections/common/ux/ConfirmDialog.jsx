import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import Iconify from "src/components/iconify";

const MAX_ITEMS = 5;

export const IRREVERSIBLE_TEXT = "This can't be undone.";

/**
 * ConfirmDialog — destructive and consequential actions, named:
 * `Delete "Refund policy review"?`; the body states consequences with counts;
 * `items` lists up to 5 names + `+3 more`; `typedConfirm` asks to type the
 * name (datasets used by experiments). `Keep` has default focus (left); the
 * confirm button sits right (red when `danger`). Enter confirms only when
 * the typed name matches, never without `typedConfirm`; Esc keeps.
 * Every confirm shares one look: the same title size, a close X beside the
 * title, an outlined Keep and a contained confirm. The action buttons carry
 * no ripple, so keyboard focus shows only the theme's focus ring.
 *
 * Props (frozen):
 * @param {boolean} props.open
 * @param {string} props.title  names the object(s)
 * @param {React.ReactNode} [props.body]  consequences, with counts
 * @param {string[]} [props.items]
 * @param {string} [props.confirmLabel="Delete"]
 * @param {string} [props.cancelLabel="Keep"]
 * @param {boolean} [props.danger=true]
 * @param {string} [props.typedConfirm]  the text to type
 * @param {boolean} [props.irreversible]  adds "This can't be undone."
 * @param {boolean} [props.busy]
 * @param {boolean} [props.confirmDisabled]  the confirm waits (an estimate
 *   still loading); unlike `busy`, Keep, Esc and an outside click still close
 * @param {Function} props.onConfirm
 * @param {Function} props.onClose
 */
export default function ConfirmDialog({
  open,
  title,
  body,
  items = [],
  confirmLabel = "Delete",
  cancelLabel = "Keep",
  danger = true,
  typedConfirm,
  irreversible = false,
  busy = false,
  confirmDisabled = false,
  onConfirm,
  onClose,
}) {
  const [typed, setTyped] = useState("");
  const keepRef = useRef(null);
  useEffect(() => {
    if (open) setTyped("");
  }, [open]);
  const ok = !typedConfirm || typed.trim() === String(typedConfirm).trim();
  const shown = items.slice(0, MAX_ITEMS);
  const more = items.length - shown.length;
  return (
    <Dialog
      open={open}
      onClose={busy ? undefined : onClose}
      maxWidth="xs"
      fullWidth
      TransitionProps={{
        onEntered: () => {
          if (!typedConfirm) keepRef.current?.focus();
        },
      }}
      onKeyDown={(e) => {
        // Keep takes focus only once the dialog has entered; before that, or
        // after a click on the text, Enter lands on the dialog itself and
        // must not confirm. Only a typed name that matches confirms on Enter.
        if (
          e.key === "Enter" &&
          typedConfirm &&
          ok &&
          !busy &&
          !confirmDisabled &&
          e.target?.tagName !== "BUTTON"
        ) {
          e.preventDefault();
          onConfirm?.();
        }
      }}
      PaperProps={{ "aria-label": title }}
    >
      {/* The dialog is named by its title, so the X sits beside it. */}
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 1,
          pr: 1.5,
        }}
      >
        <DialogTitle
          sx={{
            flex: 1,
            minWidth: 0,
            typography: "m2",
            fontWeight: "fontWeightSemiBold",
            overflowWrap: "anywhere",
          }}
        >
          {title}
        </DialogTitle>
        <IconButton
          aria-label="Close dialog"
          onClick={onClose}
          disabled={busy}
          sx={{ mt: 1.5, flexShrink: 0, color: "text.secondary" }}
        >
          <Iconify icon="solar:close-linear" />
        </IconButton>
      </Box>
      {/* The title's own bottom padding is the gap: the X row sits between
          them, so MUI's title + content rule does not apply. */}
      <DialogContent sx={{ pt: 0 }}>
        {body && (
          <Typography typography="s1" color="text.secondary" component="div">
            {body}
          </Typography>
        )}
        {irreversible && (
          <Typography
            typography="s1"
            color="text.primary"
            fontWeight="fontWeightMedium"
            sx={{ mt: body ? 1 : 0 }}
          >
            {IRREVERSIBLE_TEXT}
          </Typography>
        )}
        {shown.length > 0 && (
          <Box
            component="ul"
            sx={{
              m: 0,
              mt: 1.25,
              pl: 2.5,
              typography: "s1",
              color: "text.primary",
            }}
          >
            {shown.map((name) => (
              <li key={name}>{name}</li>
            ))}
            {more > 0 && (
              <Box
                component="li"
                sx={{ listStyle: "none", color: "text.secondary", ml: -2.5 }}
              >
                +{more} more
              </Box>
            )}
          </Box>
        )}
        {typedConfirm && (
          <Stack gap={0.75} sx={{ mt: 2 }}>
            <Typography typography="s2" color="text.secondary">
              Type <b>{typedConfirm}</b> to confirm.
            </Typography>
            <TextField
              autoFocus
              size="small"
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              inputProps={{ "aria-label": `Type ${typedConfirm} to confirm` }}
            />
          </Stack>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2.5 }}>
        <Button
          ref={keepRef}
          variant="outlined"
          color="inherit"
          onClick={onClose}
          disabled={busy}
          disableRipple
        >
          {cancelLabel}
        </Button>
        <LoadingButton
          variant="contained"
          color={danger ? "error" : "primary"}
          onClick={onConfirm}
          disabled={!ok || confirmDisabled}
          loading={busy}
          disableRipple
        >
          {confirmLabel}
        </LoadingButton>
      </DialogActions>
    </Dialog>
  );
}

ConfirmDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  title: PropTypes.string.isRequired,
  body: PropTypes.node,
  items: PropTypes.arrayOf(PropTypes.string),
  confirmLabel: PropTypes.string,
  cancelLabel: PropTypes.string,
  danger: PropTypes.bool,
  typedConfirm: PropTypes.string,
  irreversible: PropTypes.bool,
  busy: PropTypes.bool,
  confirmDisabled: PropTypes.bool,
  onConfirm: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};
