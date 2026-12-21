import React, { forwardRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";

// The pieces every Close the loop step shares: its tile in the card and the
// view of what it created, with Undo (topic.js:349-368, 1510-1517).

/**
 * One step: its number, or a check once done; its title and what it
 * creates, or "Done". A hand-off that "N/M done" does not count (Cheaper
 * model, Check in Ask) shows `icon` in place of a number. `flash` outlines
 * it for a moment when Explore or the overview sent the page here for it.
 */
export const LoopStep = forwardRef(function LoopStep(
  {
    n = null,
    icon = "solar:arrow-right-up-linear",
    title,
    meta,
    done = false,
    tip,
    onClick,
    unavailable = false,
    flash,
  },
  ref,
) {
  return (
    <Tooltip arrow describeChild title={tip}>
      <ButtonBase
        ref={ref}
        focusRipple
        data-step-done={done ? "true" : "false"}
        data-flash={flash ? "true" : undefined}
        aria-disabled={unavailable || undefined}
        onClick={unavailable ? undefined : onClick}
        sx={{
          justifyContent: "flex-start",
          alignItems: "center",
          width: "100%",
          minWidth: 0,
          gap: 1.25,
          px: 1.25,
          py: 1,
          borderRadius: 1,
          textAlign: "left",
          cursor: unavailable ? "default" : "pointer",
          outline: flash ? "2px solid" : "none",
          outlineColor: "primary.main",
          outlineOffset: -1,
          "&:hover": unavailable ? undefined : { bgcolor: "action.hover" },
          "&.Mui-focusVisible, &:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: -2,
          },
        }}
      >
        <Box
          sx={{
            width: 22,
            height: 22,
            flexShrink: 0,
            borderRadius: "50%",
            border: "1px solid",
            borderColor: done ? "status.success.solid" : "divider",
            bgcolor: done ? "status.success.solid" : "transparent",
            color: done ? "background.paper" : "text.secondary",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            typography: "s3",
            fontWeight: 600,
          }}
        >
          {done ? (
            <Iconify icon="solar:check-read-linear" width={11} />
          ) : Number.isFinite(n) ? (
            String(n)
          ) : (
            <Iconify icon={icon} width={11} />
          )}
        </Box>
        <Stack sx={{ flex: 1, minWidth: 0 }}>
          <Typography
            variant="s1"
            fontWeight={600}
            color={unavailable ? "text.secondary" : "text.primary"}
            noWrap
          >
            {title}
          </Typography>
          <Typography
            variant="s1"
            color={done ? "status.success.fg" : "text.tertiary"}
            noWrap
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {done ? "Done" : meta}
          </Typography>
        </Stack>
        {!unavailable && (
          <Iconify
            icon="solar:alt-arrow-right-linear"
            width={13}
            sx={{ color: "text.disabled", flexShrink: 0 }}
          />
        )}
      </ButtonBase>
    </Tooltip>
  );
});

LoopStep.propTypes = {
  // Null on a hand-off the count leaves out; `icon` shows instead.
  n: PropTypes.number,
  icon: PropTypes.string,
  title: PropTypes.string.isRequired,
  meta: PropTypes.string.isRequired,
  done: PropTypes.bool,
  tip: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  unavailable: PropTypes.bool,
  flash: PropTypes.bool,
};

/**
 * What a step created, opened from its done tile or its toast's "View in …":
 * its key fields, a way to open it where it lives, and Undo, which removes
 * it there.
 */
export function CreatedDrawer({
  open,
  onClose,
  title,
  where,
  rows,
  visual = null,
  openLabel,
  onOpen,
  onUndo,
  undoLabel = "Undo",
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  // Undo removes it where it lives, with anything added to it since, so it
  // asks first.
  const [confirming, setConfirming] = useState(false);
  const undo = async () => {
    setBusy(true);
    setError(null);
    try {
      await onUndo();
      onClose();
    } catch {
      setError(`Could not undo. Check ${where} and try again.`);
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };
  return (
    <SideDrawer
      open={open}
      onClose={busy ? undefined : onClose}
      size="sm"
      PaperProps={{ role: "dialog", "aria-label": title }}
    >
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              variant="m2"
              component="h2"
              fontWeight={600}
              sx={{ overflowWrap: "anywhere" }}
            >
              {title}
            </Typography>
            <Typography variant="s3" color="text.secondary">
              In {where}
            </Typography>
          </Box>
          <IconButton
            aria-label="Close"
            size="small"
            disabled={busy}
            onClick={onClose}
          >
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
        <Box sx={{ flex: 1, overflowY: "auto", px: 2.5, py: 2 }}>
          <Stack spacing={2}>
            {visual}
            <Box
              component="dl"
              sx={{
                m: 0,
                display: "grid",
                gridTemplateColumns: "max-content 1fr",
                columnGap: 2,
                rowGap: 1.5,
              }}
            >
              {rows.map((row) => (
                <React.Fragment key={row.label}>
                  <Typography
                    component="dt"
                    variant="s1"
                    color="text.secondary"
                  >
                    {row.label}
                  </Typography>
                  <Typography
                    component="dd"
                    variant="s1"
                    sx={{
                      m: 0,
                      wordBreak: "break-word",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {row.value}
                  </Typography>
                </React.Fragment>
              ))}
            </Box>
            {confirming && (
              <Alert
                severity="warning"
                action={
                  <Stack direction="row" spacing={0.5}>
                    <Button
                      size="small"
                      color="inherit"
                      disabled={busy}
                      onClick={() => setConfirming(false)}
                    >
                      Keep
                    </Button>
                    <Button
                      size="small"
                      variant="contained"
                      color="error"
                      disabled={busy}
                      onClick={undo}
                    >
                      {busy ? "Removing…" : "Remove"}
                    </Button>
                  </Stack>
                }
              >
                This removes it from {where}, with anything added to it since.
              </Alert>
            )}
            {error && <Alert severity="error">{error}</Alert>}
          </Stack>
        </Box>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {onUndo && (
            <Button
              size="small"
              color="inherit"
              disabled={busy || confirming}
              onClick={() => setConfirming(true)}
            >
              {undoLabel}
            </Button>
          )}
          <Box sx={{ flex: 1 }} />
          {onOpen && (
            <Button
              size="small"
              variant="outlined"
              disabled={busy}
              onClick={onOpen}
            >
              {openLabel}
            </Button>
          )}
          <Button
            size="small"
            variant="outlined"
            disabled={busy}
            onClick={onClose}
          >
            Close
          </Button>
        </Stack>
      </Stack>
    </SideDrawer>
  );
}

CreatedDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  title: PropTypes.string.isRequired,
  where: PropTypes.string.isRequired,
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      value: PropTypes.node.isRequired,
    }),
  ).isRequired,
  visual: PropTypes.node,
  openLabel: PropTypes.string,
  onOpen: PropTypes.func,
  onUndo: PropTypes.func,
  undoLabel: PropTypes.string,
};
