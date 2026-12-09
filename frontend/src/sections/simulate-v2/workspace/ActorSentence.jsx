import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  Popover,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";

/*
  The pieces the Add actor drawer writes its settings with: a sentence of
  plain words and tokens. A token shows a setting's value and opens its
  choices in place; an unset optional one is outlined with a plus, and one
  that blocks saving is red.
*/

const tokenSx =
  ({ empty, danger, open, mono }) =>
  (theme) => ({
    display: "inline-flex",
    alignItems: "center",
    gap: 0.5,
    height: 24,
    px: 0.875,
    my: 0.25,
    borderRadius: 0.5,
    verticalAlign: "middle",
    typography: "s2",
    fontWeight: empty ? 400 : 500,
    fontFamily: mono ? "ui-monospace, Menlo, monospace" : undefined,
    maxWidth: "100%",
    color: danger
      ? "status.danger.fg"
      : empty
        ? "text.tertiary"
        : "text.primary",
    bgcolor: empty || danger ? "transparent" : "action.selected",
    boxShadow: `inset 0 0 0 1px ${
      danger
        ? theme.palette.status?.danger?.border || theme.palette.error.main
        : open
          ? theme.palette.text.secondary
          : empty
            ? theme.palette.divider
            : "transparent"
    }`,
    "&:hover": {
      boxShadow: `inset 0 0 0 1px ${theme.palette.text.disabled}`,
    },
    "&:focus-visible": {
      outline: `2px solid ${theme.palette.primary.main}`,
      outlineOffset: 1,
    },
  });

/** The words between tokens. */
export function Words({ children }) {
  return (
    <Box component="span" sx={{ color: "text.secondary" }}>
      {children}
    </Box>
  );
}
Words.propTypes = { children: PropTypes.node };

/** One clickable value in a sentence. */
export function Token({
  label,
  empty,
  danger,
  open,
  mono,
  chevron = true,
  onClick,
  ariaLabel,
}) {
  return (
    <ButtonBase
      disableRipple
      aria-haspopup="dialog"
      aria-expanded={open}
      aria-label={ariaLabel}
      onClick={onClick}
      sx={tokenSx({ empty, danger, open, mono })}
    >
      {empty && <Iconify icon="solar:add-circle-linear" width={12} />}
      <Box
        component="span"
        sx={{
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {label}
      </Box>
      {chevron && !empty && (
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={12}
          sx={{ color: "text.tertiary", flexShrink: 0 }}
        />
      )}
    </ButtonBase>
  );
}
Token.propTypes = {
  label: PropTypes.node,
  empty: PropTypes.bool,
  danger: PropTypes.bool,
  open: PropTypes.bool,
  mono: PropTypes.bool,
  chevron: PropTypes.bool,
  onClick: PropTypes.func,
  ariaLabel: PropTypes.string,
};

/** The small panel a token opens: its title, a close cross, its choices. */
function TokenPanel({ anchor, onClose, title, width = 280, children, note }) {
  return (
    <Popover
      open={Boolean(anchor)}
      anchorEl={anchor}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      slotProps={{
        paper: {
          sx: {
            width,
            mt: 0.5,
            p: 0.5,
            border: "1px solid",
            borderColor: "divider",
          },
        },
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ pl: 1.25, pr: 0.25, pt: 0.25, pb: 0.5 }}
      >
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {title}
        </Typography>
        <IconButton size="small" aria-label="Close" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={14} />
        </IconButton>
      </Stack>
      {children}
      {note && (
        <Typography
          sx={{
            typography: "s3",
            color: "text.tertiary",
            px: 1.25,
            pt: 0.75,
            pb: 0.5,
            mt: 0.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {note}
        </Typography>
      )}
    </Popover>
  );
}
TokenPanel.propTypes = {
  anchor: PropTypes.any,
  onClose: PropTypes.func.isRequired,
  title: PropTypes.string,
  width: PropTypes.number,
  children: PropTypes.node,
  note: PropTypes.node,
};

/** A token whose value is one of a list. */
export function ChoiceToken({
  title,
  value,
  options,
  onPick,
  emptyLabel,
  danger,
  mono,
  note,
  width,
}) {
  const [anchor, setAnchor] = useState(null);
  const current = options.find((o) => o.id === value);
  const close = () => setAnchor(null);
  return (
    <>
      <Token
        label={current ? current.label : emptyLabel}
        empty={!current}
        danger={danger}
        mono={mono && Boolean(current)}
        open={Boolean(anchor)}
        ariaLabel={`${title}: ${current ? current.label : emptyLabel}`}
        onClick={(e) => setAnchor(e.currentTarget)}
      />
      <TokenPanel
        anchor={anchor}
        onClose={close}
        title={title}
        note={note}
        width={width}
      >
        <Stack role="listbox" aria-label={title}>
          {options.map((o) => {
            const on = o.id === value;
            return (
              <ButtonBase
                key={o.id}
                role="option"
                aria-selected={on}
                disabled={o.disabled}
                onClick={() => {
                  onPick(o.id);
                  close();
                }}
                sx={{
                  justifyContent: "space-between",
                  alignItems: "flex-start",
                  textAlign: "left",
                  gap: 1.5,
                  px: 1.25,
                  py: 0.75,
                  borderRadius: 0.75,
                  "&:hover": { bgcolor: "action.hover" },
                  "&.Mui-disabled": { opacity: 0.5 },
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography
                    sx={{
                      typography: "s2",
                      fontWeight: on ? 500 : 400,
                      fontFamily: o.mono
                        ? "ui-monospace, Menlo, monospace"
                        : undefined,
                      color: "text.primary",
                    }}
                  >
                    {o.label}
                  </Typography>
                  {o.note && (
                    <Typography
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      {o.note}
                    </Typography>
                  )}
                </Box>
                {on && (
                  <Iconify
                    icon="solar:check-read-linear"
                    width={16}
                    sx={{ flexShrink: 0, mt: 0.25 }}
                  />
                )}
              </ButtonBase>
            );
          })}
        </Stack>
      </TokenPanel>
    </>
  );
}
ChoiceToken.propTypes = {
  title: PropTypes.string.isRequired,
  value: PropTypes.any,
  options: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.any,
      label: PropTypes.node,
      note: PropTypes.node,
      disabled: PropTypes.bool,
      mono: PropTypes.bool,
    }),
  ).isRequired,
  onPick: PropTypes.func.isRequired,
  emptyLabel: PropTypes.string,
  danger: PropTypes.bool,
  mono: PropTypes.bool,
  note: PropTypes.node,
  width: PropTypes.number,
};

/** First line of a value, with how many more lines there are. */
const summaryOf = (text) => {
  const all = String(text || "")
    .split("\n")
    .map((t) => t.trim())
    .filter(Boolean);
  if (!all.length) return "";
  return all.length > 1 ? `${all[0]} (+${all.length - 1})` : all[0];
};

/** A token whose value is typed: one line, a number, or one per line. */
export function TextToken({
  title,
  value,
  onChange,
  emptyLabel,
  placeholder,
  multiline,
  type,
  suffix = "",
  danger,
  helper,
  suggestions = [],
  mono,
}) {
  const [anchor, setAnchor] = useState(null);
  const shown = multiline ? summaryOf(value) : String(value ?? "").trim();
  return (
    <>
      <Token
        label={shown ? `${shown}${suffix}` : emptyLabel}
        empty={!shown}
        danger={danger}
        mono={mono && Boolean(shown)}
        open={Boolean(anchor)}
        ariaLabel={`${title}: ${shown || emptyLabel}`}
        onClick={(e) => setAnchor(e.currentTarget)}
      />
      <TokenPanel
        anchor={anchor}
        onClose={() => setAnchor(null)}
        title={title}
        width={320}
      >
        <Box sx={{ px: 1, pb: 1 }}>
          <TextField
            autoFocus
            size="small"
            fullWidth
            type={type}
            value={value ?? ""}
            placeholder={placeholder}
            multiline={multiline}
            minRows={multiline ? 3 : undefined}
            helperText={helper}
            onChange={(e) => onChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !multiline) setAnchor(null);
            }}
            inputProps={{
              "aria-label": title,
              ...(type === "number" ? { min: 0 } : {}),
              style: mono
                ? { fontFamily: "ui-monospace, Menlo, monospace" }
                : undefined,
            }}
          />
          {suggestions.length > 0 && (
            <Stack direction="row" sx={{ flexWrap: "wrap", gap: 0.5, mt: 1 }}>
              {suggestions.map((s) => (
                <ButtonBase
                  key={s}
                  onClick={() => {
                    onChange(
                      multiline && String(value || "").trim()
                        ? `${String(value).trim()}\n${s}`
                        : s,
                    );
                    if (!multiline) setAnchor(null);
                  }}
                  sx={{
                    typography: "s3",
                    px: 0.75,
                    height: 22,
                    borderRadius: 0.5,
                    border: "1px solid",
                    borderColor: "divider",
                    color: "text.secondary",
                    "&:hover": { bgcolor: "action.hover" },
                  }}
                >
                  {s}
                </ButtonBase>
              ))}
            </Stack>
          )}
          {String(value ?? "").trim() !== "" && type !== "number" && (
            <Stack direction="row" justifyContent="flex-end" sx={{ mt: 1 }}>
              <Button
                size="small"
                startIcon={
                  <Iconify
                    icon="solar:trash-bin-minimalistic-linear"
                    width={14}
                  />
                }
                onClick={() => {
                  onChange("");
                  setAnchor(null);
                }}
                sx={{ color: "text.secondary" }}
              >
                Clear
              </Button>
            </Stack>
          )}
        </Box>
      </TokenPanel>
    </>
  );
}
TextToken.propTypes = {
  title: PropTypes.string.isRequired,
  value: PropTypes.any,
  onChange: PropTypes.func.isRequired,
  emptyLabel: PropTypes.string,
  placeholder: PropTypes.string,
  multiline: PropTypes.bool,
  type: PropTypes.string,
  suffix: PropTypes.string,
  danger: PropTypes.bool,
  helper: PropTypes.node,
  suggestions: PropTypes.arrayOf(PropTypes.string),
  mono: PropTypes.bool,
};

/** A line of words and tokens. */
export function Sentence({ children }) {
  return (
    <Typography
      component="div"
      sx={{ typography: "s1", lineHeight: "28px", color: "text.secondary" }}
    >
      {children}
    </Typography>
  );
}
Sentence.propTypes = { children: PropTypes.node };

/** One numbered step of the actor's part in a run. */
export function Step({ n, label, last, children }) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: "20px minmax(0, 1fr)",
        columnGap: 1.25,
      }}
    >
      <Stack alignItems="center" aria-hidden>
        <Box
          sx={{
            width: 20,
            height: 20,
            mt: 0.25,
            flexShrink: 0,
            borderRadius: "50%",
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            typography: "s3",
            fontWeight: 500,
            color: "text.secondary",
          }}
        >
          {n}
        </Box>
        {!last && (
          <Box sx={{ flex: 1, width: "1px", bgcolor: "divider", my: 0.5 }} />
        )}
      </Stack>
      <Box sx={{ pb: last ? 0 : 1.75, minWidth: 0 }}>
        <Typography
          sx={{ typography: "s2", fontWeight: 500, color: "text.primary" }}
        >
          {label}
        </Typography>
        {children}
      </Box>
    </Box>
  );
}
Step.propTypes = {
  n: PropTypes.number,
  label: PropTypes.string,
  last: PropTypes.bool,
  children: PropTypes.node,
};

/** A section's quiet heading. */
export function SectionLabel({ children }) {
  return (
    <Typography
      component="h3"
      sx={{ typography: "s3", fontWeight: 500, color: "text.tertiary", mb: 1 }}
    >
      {children}
    </Typography>
  );
}
SectionLabel.propTypes = { children: PropTypes.node };
