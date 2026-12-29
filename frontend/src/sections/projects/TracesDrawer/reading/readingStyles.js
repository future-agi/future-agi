// How the AI's reading looks in the left column, and in one column as the line
// under the bar that opens in place. Beside the sheet of the words
// (reader/readerStyles), whose marks, letters and buttons it uses. Sizes are in
// pixels.
//
// `data-wrong`: by the newest word of a person the reading is wrong; its title
// and its sentence step back.

const strongIcon = "var(--ds-icon-strong)";
const COARSE = "@media (pointer: coarse)";
const CONTRAST = "@media (forced-colors: active)";
const cut = {
  overflow: "hidden",
  whiteSpace: "nowrap",
  textOverflow: "ellipsis",
};

const claim = {
  "& h2": { typography: "title_md", textWrap: "balance" },
  "& .why": { typography: "reading", mt: "6px", textWrap: "pretty" },
  "&[data-wrong]": {
    "& h2, & .why, & .st": { color: "text.secondary" },
  },
  // Where: the turn that broke as a way there, then the letters of its quotes;
  // letters of other turns stand behind their own turn.
  "& .spot": {
    display: "flex",
    flexWrap: "wrap",
    alignItems: "center",
    gap: "2px 4px",
    mt: "8px",
    color: "text.secondary",
    "& .ref": { color: "text.primary", fontWeight: 500 },
    "& .ref.red": {
      color: "status.danger.fg",
      textDecorationColor: "currentColor",
    },
    "& .nums": {
      whiteSpace: "nowrap",
      [COARSE]: { "& .fn": { marginInlineStart: "20px" } },
    },
    "& .fn": { marginInline: "3px 0", verticalAlign: "-3px" },
  },
  "& .sp2": {
    display: "inline-flex",
    alignItems: "center",
    ml: "6px",
    color: "text.tertiary",
    "& .fn": { marginInlineStart: "5px" },
  },
  "& .spot > .sp2:first-of-type": { ml: 0 },
  // Whether it is so: who says it, and the two answers at the end of the line.
  "& .review": {
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    gap: "12px",
    minHeight: 26,
    mt: "10px",
  },
  "& .state": {
    display: "flex",
    flex: "0 1 auto",
    minWidth: 0,
    overflow: "hidden",
    whiteSpace: "pre",
    typography: "s1",
    color: "text.tertiary",
    "& > span": { flex: "none" },
    // A long name gives way, what was said of the reading does not.
    "& > bdi": { ...cut, flex: "0 1 auto", minWidth: 0 },
    "&:focus-visible": { outlineOffset: "-2px" },
    "&.wrong": { color: "text.primary", fontWeight: 500 },
  },
  "& .judge": { flex: "none", display: "flex", gap: "6px" },
  "& .judge .MuiButton-root, & .where .MuiButton-root": {
    height: 24,
    minHeight: 24,
    minWidth: 0,
    px: "8px",
    "&[aria-pressed='true']": {
      bgcolor: "action.selected",
      color: "text.primary",
      borderColor: "text.primary",
      // As clear as the frame of the focus; the button keeps its size.
      borderWidth: "2px",
      px: "7px",
    },
    [COARSE]: { height: 36 },
  },
  "& .where": {
    mt: "8px",
    "& > p": { color: "text.secondary", mb: "6px" },
    "& .answers": { display: "flex", flexWrap: "wrap", gap: "6px" },
  },
  "& .where > .text": { ml: "-6px" },
  // What does not fit between the reading and the words.
  "& .audit": {
    mt: "10px",
    display: "grid",
    gap: "4px",
    fontWeight: 500,
    "& li": { display: "flex", gap: "6px" },
    "& svg, & .iconify": { flex: "none", mt: "2px", color: strongIcon },
  },
  "& dl": { mt: "12px", display: "grid", gap: "6px" },
  "& dt, & dd": { display: "inline" },
  "& dt": { fontWeight: 500, marginInlineEnd: "2px" },
  "& dd": { color: "text.secondary" },
  "& dd strong": { fontWeight: 500, color: "text.primary" },
  "& dd a.ref, & dd .ref": { color: "inherit" },
  // The way out of the topic stands at its name, at the right end.
  "& .row": { position: "relative", p: 0 },
  "& .row:has(.rm)": { pr: "56px" },
  "& .row:has(.rm[aria-disabled])": { pr: "76px" },
  "& .press.rm": {
    position: "absolute",
    right: "-6px",
    top: "-3px",
    color: "text.tertiary",
    "&:hover": { color: "text.primary" },
  },
  "& .still": { display: "block", color: "text.tertiary" },
  "& .grouping": { color: "text.tertiary" },
};

// One column, once the reading has scrolled away, or from the start where the
// conversation opened at its beginning: one line with its title.
const stuck = {
  "&.stuck": {
    position: "absolute",
    zIndex: 5,
    inset: "48px 0 auto",
    height: 36,
    display: "flex",
    alignItems: "center",
    px: "max(16px, calc(50% - 260px))",
    bgcolor: "background.paper",
    borderBottom: "1px solid",
    borderBottomColor: "border.subtle",
    visibility: "hidden",
    "&[data-on]": { visibility: "visible" },
  },
  "& .st": {
    flex: "0 1 auto",
    minWidth: 0,
    display: "flex",
    alignItems: "center",
    gap: "4px",
    height: 28,
    typography: "reading_side",
    fontWeight: 600,
    "& > span": cut,
    "& svg, & .iconify": { flex: "none", color: "var(--ds-icon-default)" },
    "&[aria-expanded='true'] > .chevron": { transform: "rotate(180deg)" },
  },
  "& .told": {
    position: "absolute",
    inset: "36px 0 auto",
    p: "0 16px 16px",
    maxHeight: "60vh",
    overflow: "auto",
    bgcolor: "background.paper",
    borderBottom: "1px solid",
    borderBottomColor: "border.default",
    boxShadow: (theme) => theme.customShadows?.dropdown,
    clipPath: "inset(0 0 -40px)",
    "& > *": { maxWidth: 520, mx: "auto" },
    "& .why": { mt: 0 },
  },
};

const contrast = {
  [CONTRAST]: {
    "& [aria-pressed='true']": {
      outline: "1px solid",
      outlineOffset: "-1px",
    },
  },
};

export const claimSx = { ...claim, ...contrast };
export const stuckSx = { ...claim, ...stuck, ...contrast };
