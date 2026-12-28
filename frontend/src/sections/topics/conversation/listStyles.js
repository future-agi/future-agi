// How the conversations of a topic look as a list: in the place of the left
// column, or a sheet over the words in one column; and one row of it, which the
// topic page's own list shows too. Sizes are in pixels.

const RADIUS = { md: "6px", lg: "8px" };
const COARSE = "@media (pointer: coarse)";
const CONTRAST = "@media (forced-colors: active)";
const cut = {
  overflow: "hidden",
  whiteSpace: "nowrap",
  textOverflow: "ellipsis",
};

/** One row: its name, how it ended, what the user asked or the words that
 * broke. The row in sight is open: its sentence stands in the place of what
 * was asked, which one sees beside the list. */
export const rowSx = {
  "& .row": {
    display: "grid",
    gridTemplateColumns: "minmax(0, 1fr) auto",
    gap: "1px 10px",
    width: "100%",
    p: "8px",
    textAlign: "left",
    borderRadius: RADIUS.md,
    typography: "reading_side",
    "&:hover": { bgcolor: "action.hover" },
    "&[aria-current]": { bgcolor: "action.selected" },
    "&:focus-visible": { outlineOffset: "-2px" },
    "& .t": { ...cut, fontWeight: 600 },
    "&.was .t": { fontWeight: 400 },
    "& .o": {
      typography: "s1",
      lineHeight: "18px",
      color: "text.secondary",
      "&.usual": { color: "text.tertiary" },
    },
    "& .a, & .s": {
      ...cut,
      gridColumn: "1 / -1",
      unicodeBidi: "plaintext",
      lineHeight: "20px",
    },
    "& .s": { color: "text.secondary" },
    "& .q": { textUnderlineOffset: "3px", p: 0 },
    "& .q:not(.red)": { background: "none" },
    "& .y": {
      display: "none",
      gridColumn: "1 / -1",
      p: "1px 0 3px",
      textWrap: "pretty",
    },
    "&[aria-current] .y, &:focus-visible .y": { display: "block" },
    "&[aria-current] .y ~ .s, &:focus-visible .y ~ .s": { pt: "1px" },
    "&[aria-current]:has(.y) .a, &:focus-visible:has(.y) .a": {
      display: "none",
    },
    "&[aria-current] .s": {
      display: "-webkit-box",
      WebkitLineClamp: 2,
      WebkitBoxOrient: "vertical",
      whiteSpace: "normal",
    },
    "&[aria-current] .t": { whiteSpace: "normal" },
    [CONTRAST]: {
      "&[aria-current]": { outline: "1px solid", outlineOffset: "-1px" },
    },
  },
};

export const listSx = {
  position: "absolute",
  zIndex: 9,
  top: 42,
  left: 16,
  right: 16,
  p: "0 8px 8px",
  maxHeight: "min(520px, 72vh)",
  overflow: "auto",
  borderRadius: RADIUS.lg,
  bgcolor: "background.overlay",
  boxShadow: (theme) => theme.customShadows?.dropdown,
  // Beside two columns it stands in the place of the left one, so the words
  // that broke stay in sight.
  "&[data-wide]": {
    top: 48,
    left: 0,
    right: "auto",
    bottom: 0,
    width: 368,
    maxHeight: "none",
    p: "0 12px 24px",
    borderRadius: 0,
    boxShadow: "none",
    bgcolor: "background.paper",
    borderRight: "1px solid",
    borderRightColor: "border.subtle",
  },
  // Its head stays while the rows scroll under it.
  "& .top": {
    position: "sticky",
    zIndex: 1,
    top: 0,
    mx: "-8px",
    mb: "4px",
    p: "10px 8px 8px 16px",
    bgcolor: "inherit",
    borderBottom: "1px solid",
    borderBottomColor: "border.subtle",
  },
  "&[data-wide] .top": { mx: "-12px", p: "10px 12px 8px 20px" },
  "& .lh h3": { ...cut, minWidth: 0 },
  "& .tally": {
    typography: "s1",
    fontVariantNumeric: "tabular-nums",
    color: "text.tertiary",
  },
  "& .parts": { display: "flex", flexWrap: "wrap", gap: "4px", pt: "8px" },
  "& .press.part": {
    typography: "label_md",
    display: "inline-flex",
    alignItems: "center",
    gap: "5px",
    minHeight: 24,
    px: "8px",
    border: "1px solid",
    borderColor: "border.default",
    borderRadius: RADIUS.md,
    "&:hover": { bgcolor: "action.hover" },
    "&[aria-pressed='true']": {
      bgcolor: "action.selected",
      borderColor: (theme) => theme.palette.border.strong,
    },
    "& span": {
      fontWeight: 400,
      fontVariantNumeric: "tabular-nums",
      color: "text.tertiary",
    },
    [COARSE]: { minHeight: 36 },
    [CONTRAST]: {
      "&[aria-pressed='true']": {
        outline: "1px solid",
        outlineOffset: "-1px",
      },
    },
  },
  // A row that is brought into sight stops below the head.
  "& .row": { scrollMarginBlock: "120px 8px" },
  "& .edge": { display: "flex", justifyContent: "center", py: "4px" },
};
