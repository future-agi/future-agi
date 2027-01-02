import React, { forwardRef, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  FormControlLabel,
  IconButton,
  Radio,
  RadioGroup,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import { useSettledClose } from "../settledClose";

// The pieces every Close the loop step shares: its tile in the card, the
// choice inside a step, and the view of what it created, with Undo
// (topic.js:349-368, 1510-1517).

/**
 * One step: its number, or a check once done; its title and what it
 * creates, or what it made ("Done" unless `doneText` says it better). One
 * that is done but `quiet` (an alert with too little to judge) keeps its
 * text plain. A hand-off that "N/M done" does not count (Cheaper model)
 * shows `icon` in place of a number. `flash` outlines it for a moment when
 * Explore or the overview sent the page here for it.
 */
export const LoopStep = forwardRef(function LoopStep(
  {
    n = null,
    icon = "solar:arrow-right-up-linear",
    title,
    meta,
    done = false,
    doneText = "Done",
    quiet = false,
    tip,
    onClick,
    unavailable = false,
    flash,
  },
  ref,
) {
  return (
    // The hint lies over the next step on a phone: never in the way of a click.
    <Tooltip arrow describeChild disableInteractive title={tip}>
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
          // A button brings the browser's own font along.
          fontFamily: "inherit",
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
            color={done && !quiet ? "status.success.fg" : "text.tertiary"}
            noWrap
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {done ? doneText : meta}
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
  doneText: PropTypes.string,
  quiet: PropTypes.bool,
  tip: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  unavailable: PropTypes.bool,
  flash: PropTypes.bool,
};

/**
 * `[tile, fromTile]` of a step: the ref of its tile, and what opens a drawer
 * from there. A toast's button is gone by the time the drawer it opened closes,
 * so the keyboard goes back to the tile.
 */
export function useTile() {
  const tile = useRef(null);
  const fromTile = (open) => () => {
    tile.current?.focus({ preventScroll: true });
    open();
  };
  return [tile, fromTile];
}

/**
 * A choice between equals inside a step: each says in one line what one
 * gets and what it needs, and, on the right, what it costs or that it was
 * made. Arrow keys move between them, as in any radio group.
 */
export function ChoiceList({ label, value, onChange, options, disabled }) {
  return (
    <RadioGroup
      aria-label={label}
      value={value}
      onChange={(_, next) => onChange(next)}
      sx={{ gap: 0.5, mx: -1 }}
    >
      {options.map((option) => (
        <FormControlLabel
          key={option.value}
          value={option.value}
          disabled={disabled}
          control={<Radio size="small" sx={{ p: 0.5, mt: -0.25 }} />}
          disableTypography
          label={
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Stack direction="row" alignItems="baseline" gap={1}>
                <Typography variant="s1" fontWeight={600} sx={{ flex: 1 }}>
                  {option.title}
                </Typography>
                <Typography
                  variant="s3"
                  color={option.made ? "status.success.fg" : "text.secondary"}
                  sx={{ flexShrink: 0 }}
                >
                  {option.state}
                </Typography>
              </Stack>
              <Typography variant="s1" color="text.secondary" component="p">
                {option.text}
              </Typography>
            </Box>
          }
          sx={{
            m: 0,
            px: 1,
            py: 1,
            gap: 1,
            alignItems: "flex-start",
            borderRadius: 1,
            bgcolor: option.value === value ? "action.selected" : "transparent",
            "&:hover": {
              bgcolor:
                option.value === value ? "action.selected" : "action.hover",
            },
            "& .MuiFormControlLabel-label": { flex: 1, minWidth: 0 },
          }}
        />
      ))}
    </RadioGroup>
  );
}

ChoiceList.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  options: PropTypes.arrayOf(
    PropTypes.shape({
      value: PropTypes.string.isRequired,
      title: PropTypes.string.isRequired,
      text: PropTypes.string.isRequired,
      state: PropTypes.string,
      made: PropTypes.bool,
    }),
  ).isRequired,
};

/**
 * Undo, for a view of what a step made: its button and, once pressed, what
 * it will do and Remove, for it removes the thing where it lives. `text`
 * says exactly what goes and what stays.
 */
export function useUndo({ onUndo, onDone, text, where }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [confirming, setConfirming] = useState(false);
  const undo = async () => {
    setBusy(true);
    setError(null);
    try {
      await onUndo();
      onDone?.();
    } catch {
      setError(`Could not undo. Check ${where} and try again.`);
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };
  if (!onUndo) return { busy: false, button: null, notice: null };
  return {
    busy,
    button: (
      <Button
        size="small"
        color="inherit"
        disabled={busy || confirming}
        onClick={() => setConfirming(true)}
        sx={{ mr: "auto" }}
      >
        Undo
      </Button>
    ),
    notice: (
      <>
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
            {text}
          </Alert>
        )}
        {error && <Alert severity="error">{error}</Alert>}
      </>
    ),
  };
}

/**
 * What a step created, opened from its done tile or its toast: its key
 * fields, a way to open it where it lives, and Undo, which removes it there.
 */
export function CreatedDrawer({
  open,
  onClose,
  title,
  where,
  rows,
  visual = null,
  children = null,
  openLabel,
  onOpen,
  action = null,
  onUndo,
  undoText,
}) {
  const settledClose = useSettledClose(onClose);
  const undo = useUndo({ onUndo, onDone: onClose, text: undoText, where });
  const { busy } = undo;
  return (
    <SideDrawer
      open={open}
      onClose={busy ? undefined : settledClose}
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
            {children}
            {undo.notice}
          </Stack>
        </Box>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="flex-end"
          flexWrap="wrap"
          gap={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {undo.button}
          {action}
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
  children: PropTypes.node,
  openLabel: PropTypes.string,
  onOpen: PropTypes.func,
  // One more action beside Open: Resume, Change alert.
  action: PropTypes.node,
  onUndo: PropTypes.func,
  // What Undo removes and what stays, asked before it does.
  undoText: PropTypes.string,
};
