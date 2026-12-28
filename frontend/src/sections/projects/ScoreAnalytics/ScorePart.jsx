import React, { useCallback } from "react";
import PropTypes from "prop-types";
import { Box, Button, Typography } from "@mui/material";
import { format } from "date-fns";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { Hint } from "./scoreParts";

// The frame of a part of one score's page, and its lists that show a few and
// then all.

export const text12 = { fontSize: 12, lineHeight: "18px" };
export const NUM = { fontVariantNumeric: "tabular-nums" };
/** A row of a list, as wide as its part with room for the hover. */
export const ROW_SX = {
  display: "grid",
  alignItems: "center",
  columnGap: 1.25,
  minHeight: 28,
  width: (theme) => `calc(100% + 2 * ${theme.spacing(0.75)})`,
  px: 0.75,
  mx: -0.75,
  boxSizing: "border-box",
};

export const LIST_SX = { m: 0, p: 0, listStyle: "none" };
export const COUNT_SX = { ...text12, ...NUM, textAlign: "right" };

/** What is unusual about the drawing above; empty ones are left out. What a
 * mark means is written at the mark. */
export const Notes = ({ notes }) =>
  notes.filter(Boolean).map((text) => (
    <Typography
      key={text}
      variant="caption"
      component="p"
      sx={{ color: "text.tertiary", mt: 0.5 }}
    >
      {text}
    </Typography>
  ));

/** `id` is for a part that a link leads to; `hint` says what the part leaves
 * out, on its title. */
export function Part({ id, title, hint, aside, children, sx }) {
  return (
    <Box
      component="section"
      id={id}
      aria-label={typeof title === "string" ? title : undefined}
      tabIndex={id ? -1 : undefined}
      sx={{ px: 2, pt: 1.5, pb: 2, minWidth: 0, outline: "none", ...sx }}
    >
      <Box
        sx={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          columnGap: 2,
          rowGap: 0.5,
          mb: 1,
        }}
      >
        <Typography
          component="h2"
          sx={{ fontSize: 13, lineHeight: "18px", fontWeight: 600 }}
        >
          {hint ? <Hint title={hint}>{title}</Hint> : title}
        </Typography>
        {aside}
      </Box>
      {children}
    </Box>
  );
}
Part.propTypes = {
  id: PropTypes.string,
  title: PropTypes.node,
  hint: PropTypes.string,
  aside: PropTypes.node,
  children: PropTypes.node,
  sx: PropTypes.object,
};

export function ShowMore({ open, onClick, children, disabled, isInline }) {
  return (
    <Button
      size="small"
      onClick={onClick}
      disabled={disabled}
      aria-expanded={open}
      sx={{
        px: 0.75,
        color: "text.link",
        ...(isInline
          ? { minWidth: 0, minHeight: 0, py: 0 }
          : { mt: 0.5, ml: -0.75 }),
      }}
    >
      {children}
    </Button>
  );
}
ShowMore.propTypes = {
  open: PropTypes.bool,
  onClick: PropTypes.func,
  children: PropTypes.node,
  disabled: PropTypes.bool,
  isInline: PropTypes.bool,
};

/** A range of more answers than are read at once: from when on they count. */
export function CountedSince({ at }) {
  if (!at) return null;
  return (
    <Typography
      role="note"
      sx={{ ...text12, color: "text.secondary", mb: 1.5 }}
    >
      This range holds more answers than one page counts. The numbers cover
      those given since {format(new Date(at), "d MMM yyyy, HH:mm")}. Pick a
      shorter range for all of them.
    </Typography>
  );
}
CountedSince.propTypes = { at: PropTypes.string };

/** The address keeps which lists show all, so coming back finds them so. */
export const SHOWN_PARAM = "shown";

/** Whether the list called `part` shows all: [isOpen, toggle]. */
export function useShown(part) {
  const [value, setValue, clear] = useUrlState(SHOWN_PARAM, "");
  const parts = String(value).split(",").filter(Boolean);
  const isOpen = parts.includes(part);
  const toggle = useCallback(() => {
    const now = new URLSearchParams(window.location.search).get(SHOWN_PARAM);
    const others = (now ?? "")
      .split(",")
      .filter((entry) => entry && entry !== part);
    const next = isOpen ? others : [...others, part];
    if (next.length) setValue(next.join(","));
    else clear();
  }, [part, isOpen, setValue, clear]);
  return [isOpen, toggle];
}
