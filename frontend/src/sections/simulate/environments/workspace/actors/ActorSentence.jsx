import PropTypes from "prop-types";
import { useRef, useState } from "react";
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
import { useController } from "react-hook-form";
import Iconify from "src/components/iconify";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE, OPTIONS_SHAPE } from "./actors.shapes";
import { withStart } from "./actorUtils";

const F = ACTORS_COPY.worldActors.form;
export const MONO = "ui-monospace, Menlo, monospace";
// The line saying a field's problem, which describes its control.
export const problemId = (name) => `actor-problem-${name}`;

// The pieces the actor form writes its settings with: a sentence of plain words and tokens. A token shows a
// setting's value and opens it in place; an unset one is outlined with a plus, and one with a problem is red.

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
    fontFamily: mono ? MONO : undefined,
    maxWidth: "100%",
    color: danger ? "error.main" : empty ? "text.disabled" : "text.primary",
    bgcolor: empty || danger ? "transparent" : "action.selected",
    boxShadow: `inset 0 0 0 1px ${
      danger
        ? theme.palette.error.main
        : open
          ? theme.palette.text.secondary
          : empty
            ? theme.palette.divider
            : "transparent"
    }`,
    "&:hover": { boxShadow: `inset 0 0 0 1px ${theme.palette.text.disabled}` },
    "&:focus-visible": {
      outline: `2px solid ${theme.palette.primary.main}`,
      outlineOffset: 1,
    },
    "&.Mui-disabled": { color: "text.secondary", boxShadow: "none" },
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

/** One clickable value in a sentence; `label` names the setting for assistive tech and tests. */
export function Token({
  label,
  shown,
  empty,
  danger,
  open,
  mono,
  disabled,
  onClick,
  onMouseDown,
  popup = "dialog",
  describedBy,
}) {
  return (
    <ButtonBase
      disableRipple
      aria-haspopup={popup}
      aria-expanded={open}
      aria-label={label}
      aria-invalid={danger || undefined}
      aria-describedby={describedBy}
      data-problem={danger ? "true" : undefined}
      disabled={disabled}
      onClick={onClick}
      onMouseDown={onMouseDown}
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
        {shown}
      </Box>
      {!empty && !disabled && (
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={12}
          sx={{ color: "text.disabled", flexShrink: 0 }}
        />
      )}
    </ButtonBase>
  );
}
Token.propTypes = {
  label: PropTypes.string.isRequired,
  shown: PropTypes.node,
  empty: PropTypes.bool,
  danger: PropTypes.bool,
  open: PropTypes.bool,
  mono: PropTypes.bool,
  disabled: PropTypes.bool,
  onClick: PropTypes.func,
  onMouseDown: PropTypes.func,
  popup: PropTypes.string,
  describedBy: PropTypes.string,
};

/** The small panel a token opens: its title, a close cross, its content and a note. */
export function TokenPanel({
  anchor,
  open,
  onClose,
  title,
  width = 300,
  note,
  keepMounted,
  onOpened,
  children,
}) {
  return (
    <Popover
      open={open}
      anchorEl={anchor}
      onClose={onClose}
      keepMounted={keepMounted}
      TransitionProps={onOpened ? { onEntered: onOpened } : undefined}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      slotProps={{
        paper: {
          sx: {
            width,
            maxWidth: "calc(100vw - 32px)",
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
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {title}
        </Typography>
        <IconButton size="small" aria-label={F.closeChoice} onClick={onClose}>
          <Iconify icon="solar:close-linear" width={14} />
        </IconButton>
      </Stack>
      {children}
      {note && (
        <Typography
          sx={{
            typography: "s3",
            color: "text.secondary",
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
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  title: PropTypes.string,
  width: PropTypes.number,
  note: PropTypes.node,
  keepMounted: PropTypes.bool,
  onOpened: PropTypes.func,
  children: PropTypes.node,
};

/** The choices of a list, one picked. */
export function OptionList({ label, options, value, onPick, mono }) {
  return (
    <Stack role="listbox" aria-label={label}>
      {options.map((one) => {
        const on = one.value === value;
        return (
          <ButtonBase
            key={one.value || "empty"}
            role="option"
            aria-selected={on}
            aria-disabled={one.disabled || undefined}
            disabled={Boolean(one.disabled)}
            onClick={() => onPick(one.value)}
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
                  fontFamily: mono ? MONO : undefined,
                  color: "text.primary",
                  wordBreak: "break-word",
                }}
              >
                {one.label}
              </Typography>
              {one.note && (
                <Typography
                  component="span"
                  sx={{
                    display: "block",
                    typography: "s3",
                    color: "text.secondary",
                  }}
                >
                  {one.note}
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
  );
}
OptionList.propTypes = {
  label: PropTypes.string.isRequired,
  options: OPTIONS_SHAPE.isRequired,
  value: PropTypes.any,
  onPick: PropTypes.func.isRequired,
  mono: PropTypes.bool,
};

// A sentence reads a choice in lower case after its first word: "Dana is an approver".
const lowerFirst = (text) =>
  typeof text === "string" && /^[A-Z](?![A-Z])/.test(text)
    ? text.charAt(0).toLowerCase() + text.slice(1)
    : text;

/** A token whose value is one of a list. */
export function ChoiceView({
  label,
  value,
  options,
  onPick,
  emptyLabel,
  danger,
  mono,
  note,
  width,
  disabled,
  sentenceCase = true,
  describedBy,
}) {
  const [anchor, setAnchor] = useState(null);
  const current = options.find((one) => one.value === value);
  const shown = current ? current.label : emptyLabel;
  return (
    <>
      <Token
        label={label}
        shown={sentenceCase ? lowerFirst(shown) : shown}
        empty={!current}
        danger={danger}
        mono={mono && Boolean(current)}
        disabled={disabled}
        open={Boolean(anchor)}
        popup="listbox"
        describedBy={describedBy}
        // Opens on press like a select; a click with no press before it (the keyboard) opens it too.
        onMouseDown={(event) => {
          if (event.button !== 0) return;
          event.preventDefault();
          setAnchor(event.currentTarget);
        }}
        onClick={(event) => {
          if (event.detail === 0) setAnchor(event.currentTarget);
        }}
      />
      <TokenPanel
        anchor={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        title={label}
        note={note}
        width={width}
      >
        <OptionList
          label={label}
          options={options}
          value={value}
          mono={mono}
          onPick={(next) => {
            onPick(next);
            setAnchor(null);
          }}
        />
      </TokenPanel>
    </>
  );
}
ChoiceView.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.any,
  options: OPTIONS_SHAPE.isRequired,
  onPick: PropTypes.func.isRequired,
  emptyLabel: PropTypes.string,
  danger: PropTypes.bool,
  mono: PropTypes.bool,
  note: PropTypes.node,
  width: PropTypes.number,
  disabled: PropTypes.bool,
  sentenceCase: PropTypes.bool,
  describedBy: PropTypes.string,
};

// First line of a value, with how many more lines there are.
const summaryOf = (text) => {
  const all = String(text ?? "")
    .split("\n")
    .map((one) => one.trim())
    .filter(Boolean);
  if (!all.length) return "";
  return all.length > 1 ? F.moreLines(all[0], all.length - 1) : all[0];
};

/**
 * A token whose value is typed: one line, a number, or one per line. Its input stays mounted while the panel is
 * closed, so the field is always there under its label.
 */
export function TextView({
  label,
  value,
  onChange,
  emptyLabel,
  placeholder,
  multiline,
  type,
  suffix = "",
  danger,
  helper,
  mono,
  inputProps,
  shownAs,
  describedBy,
  required,
}) {
  const [anchor, setAnchor] = useState(null);
  const input = useRef(null);
  const shown =
    shownAs || (multiline ? summaryOf(value) : String(value ?? "").trim());
  return (
    <>
      <Token
        label={F.edit(label)}
        shown={shown ? `${shown}${shownAs ? "" : suffix}` : emptyLabel}
        empty={!shown}
        danger={danger}
        mono={mono && Boolean(shown)}
        open={Boolean(anchor)}
        describedBy={describedBy}
        onClick={(event) => setAnchor(event.currentTarget)}
      />
      <TokenPanel
        anchor={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        title={label}
        width={320}
        keepMounted
        onOpened={() => input.current?.focus()}
      >
        <Box sx={{ px: 1, pb: 1 }}>
          <TextField
            inputRef={input}
            size="small"
            fullWidth
            type={type}
            value={value ?? ""}
            placeholder={placeholder}
            multiline={multiline}
            minRows={multiline ? 3 : undefined}
            required={required}
            error={danger}
            helperText={helper}
            onChange={(event) => onChange(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !multiline) {
                event.preventDefault();
                setAnchor(null);
              }
            }}
            inputProps={{
              "aria-label": label,
              "aria-describedby": describedBy,
              ...inputProps,
              style: mono ? { fontFamily: MONO } : undefined,
            }}
          />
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
                {F.clear}
              </Button>
            </Stack>
          )}
        </Box>
      </TokenPanel>
    </>
  );
}
TextView.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.any,
  onChange: PropTypes.func.isRequired,
  emptyLabel: PropTypes.string,
  placeholder: PropTypes.string,
  multiline: PropTypes.bool,
  type: PropTypes.string,
  suffix: PropTypes.string,
  danger: PropTypes.bool,
  helper: PropTypes.node,
  mono: PropTypes.bool,
  inputProps: PropTypes.object,
  // What the token reads instead of the value, such as "as long as the call lasts" for 0.
  shownAs: PropTypes.string,
  describedBy: PropTypes.string,
  required: PropTypes.bool,
};

/**
 * One field of the actor form as a token, bound to its value there; a choice when given options, else typed.
 * Writes go through `form.put`, which marks the field edited. Its problem colours it; `Problems` says it.
 */
export function FieldToken({ form, name, options, startLabel, ...rest }) {
  const { field } = useController({ name });
  const danger = Boolean(form.problems[name]) || Boolean(rest.danger);
  const describedBy = form.problems[name] ? problemId(name) : rest.describedBy;
  if (options)
    return (
      <ChoiceView
        {...rest}
        danger={danger}
        describedBy={describedBy}
        value={field.value}
        options={withStart(options, form.initial[name], startLabel)}
        onPick={(next) => form.put(name, next)}
      />
    );
  return (
    <TextView
      {...rest}
      danger={danger}
      describedBy={describedBy}
      value={field.value}
      onChange={(next) => form.put(name, next)}
    />
  );
}
FieldToken.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  name: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  options: OPTIONS_SHAPE,
  // Label for a starting value the options don't list.
  startLabel: PropTypes.string,
};

/** The problems on these fields, each on its own line under the sentence that holds them. */
export function Problems({ form, names, extra = [] }) {
  const own = names.filter((name) => form.problems[name]);
  const seen = new Set(own.map((name) => form.problems[name]));
  const more = [...new Set(extra.filter(Boolean))].filter(
    (message) => !seen.has(message),
  );
  if (!own.length && !more.length) return null;
  const line = (key, message, id) => (
    <Typography
      key={key}
      id={id}
      sx={{ typography: "s3", color: "error.main", mt: 0.25 }}
    >
      {message}
    </Typography>
  );
  return (
    <>
      {own.map((name) => line(name, form.problems[name], problemId(name)))}
      {more.map((message) => line(message, message))}
    </>
  );
}
Problems.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  names: PropTypes.arrayOf(PropTypes.string).isRequired,
  extra: PropTypes.arrayOf(PropTypes.string),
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

/** A quiet line of help under a sentence. */
export function Hint({ children, error, id }) {
  return (
    <Typography
      id={id}
      sx={{ typography: "s3", color: error ? "error.main" : "text.secondary" }}
    >
      {children}
    </Typography>
  );
}
Hint.propTypes = {
  children: PropTypes.node,
  error: PropTypes.bool,
  id: PropTypes.string,
};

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
          component="h4"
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
      sx={{ typography: "s3", fontWeight: 500, color: "text.secondary", mb: 1 }}
    >
      {children}
    </Typography>
  );
}
SectionLabel.propTypes = { children: PropTypes.node };
