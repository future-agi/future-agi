// How the session screen looks around the words: its bar, the head over the
// words with the search and the timeline, the left column, the label form,
// the evals and every state. One sheet on the root, after the sheet of the
// words themselves (reader/readerStyles), with the same four sizes of text
// and every colour a token.
//
// `data-wide` on the root: two columns, by the screen's own width.
// `data-tight`: a screen narrower than 440 px. `data-form`: the label form is
// open. `data-page`: the screen is a page of its own, not a drawer.

const RADIUS = { sm: "4px", md: "6px", lg: "8px", xl: "12px" };
const icon = "var(--ds-icon-default)";
const strongIcon = "var(--ds-icon-strong)";
const mutedIcon = "var(--ds-icon-muted)";
const accent = "var(--ds-accent-solid)";
const fast = "var(--ds-duration-fast)";
const tabular = { fontVariantNumeric: "tabular-nums" };
const cut = {
  overflow: "hidden",
  whiteSpace: "nowrap",
  textOverflow: "ellipsis",
};
const COARSE = "@media (pointer: coarse)";
// A window this low (400 % zoom): the bars scroll away with the page.
const LOW = "@media (max-height: 480px)";
const CONTRAST = "@media (forced-colors: active)";
const line = (side) => ({
  [`border${side}`]: "1px solid",
  [`border${side}Color`]: "border.subtle",
});
// The ring every field of the product has while it is the one.
const ring = "var(--ds-shadow-focus-input)";
const focusRing = { borderColor: "border.focus", boxShadow: ring };
// A box that goes on below fades there.
const goesOn = (() => {
  const fade = "linear-gradient(black calc(100% - 20px), transparent)";
  return { maskImage: fade, WebkitMaskImage: fade };
})();

const frame = {
  position: "relative",
  height: "100%",
  minWidth: 0,
  display: "flex",
  flexDirection: "column",
  bgcolor: "background.paper",
  "&:focus-visible": { outline: "none" },
};

const bar = {
  "& .bar": {
    position: "relative",
    zIndex: 6,
    flex: "none",
    display: "flex",
    alignItems: "center",
    gap: "8px",
    height: 48,
    p: "0 12px 0 16px",
    bgcolor: "background.paper",
    ...line("Bottom"),
    "& .MuiButton-root": { flex: "none", px: "10px" },
    "& .MuiIconButton-root": {
      width: 28,
      height: 28,
      flex: "none",
      color: strongIcon,
      borderRadius: RADIUS.md,
    },
    [COARSE]: {
      // The theme's own least height for touch would fill the bar.
      "& .MuiButton-root, & .nth, & .fline": { height: 36, minHeight: 36 },
      "& .MuiIconButton-root": { width: 36, height: 36 },
    },
  },
  "&[data-wide] .bar": { p: "0 16px 0 24px" },
  "& .nth": {
    typography: "label_md",
    ...tabular,
    display: "inline-flex",
    alignItems: "center",
    justifyContent: "space-between",
    gap: "4px",
    flex: "none",
    height: 28,
    px: "8px",
    borderRadius: RADIUS.md,
    bgcolor: "background.muted",
    whiteSpace: "nowrap",
    "&:hover": { bgcolor: "action.selected" },
    "& .only": { fontWeight: 400, color: "text.secondary" },
    "& svg, & .iconify": { color: icon },
  },
  "& span.nth:hover": { bgcolor: "background.muted" },
  "&[data-wide] .nth": { minWidth: 76, ml: "-8px" },
  // When, how long, how many, how dear, whose: the same place in every
  // session, whatever is open below it.
  "& .fline": {
    typography: "reading_side",
    ...tabular,
    display: "inline-flex",
    alignItems: "center",
    gap: "4px",
    flex: "0 1 auto",
    minWidth: 0,
    height: 28,
    px: "8px",
    ml: "-8px",
    borderRadius: RADIUS.md,
    color: "text.secondary",
    "& > svg, & > .iconify": { flex: "none", color: icon },
  },
  "& .press.fline": { px: "8px" },
  "& .press.fline:hover, & .fline[aria-expanded='true']": {
    bgcolor: "action.hover",
  },
  "& .nth + .fline": { ml: "-2px" },
  "& .fl2": {
    ...cut,
    minWidth: 0,
    "& b": { fontWeight: 600, color: "text.primary" },
    "& > * + *::before": {
      content: '"\\00a0·\\00a0 "',
      fontWeight: 400,
      color: "text.tertiary",
    },
  },
  "& .tools1": {
    ml: "auto",
    flex: "none",
    display: "flex",
    gap: "4px",
    // The comments, beside the bare icons of the others.
    "& .MuiButton-root": { px: "6px", color: strongIcon },
    "& .MuiButton-startIcon .iconify, & .MuiButton-startIcon svg": {
      width: 16,
      height: 16,
      color: strongIcon,
    },
  },
  "& .walk": { flex: "none", display: "flex", gap: "6px" },
  "&:not([data-wide]) .far": { display: "none" },
  "&[data-tight] .bar": { gap: "4px" },
  "&[data-tight] .walk .MuiButton-root": { px: "8px" },
  // What the opener says of it. A long one scrolls: the words keep most of the
  // screen.
  "& .notice": { flex: "none", maxHeight: "40%", overflow: "auto" },
};

const head = {
  "& .main": {
    display: "flex",
    flexDirection: "column",
    minWidth: 0,
    minHeight: 0,
    containerType: "inline-size",
    containerName: "main",
  },
  "& .over": {
    flex: "none",
    display: "flex",
    alignItems: "center",
    gap: "8px",
    height: 40,
    px: "16px",
    ...line("Bottom"),
    "& .MuiIconButton-root": {
      width: 28,
      height: 28,
      flex: "none",
      color: strongIcon,
      borderRadius: RADIUS.md,
    },
    "& .small.MuiIconButton-root": { width: 24, height: 24 },
    "& .MuiIconButton-root.Mui-disabled": { color: mutedIcon },
  },
  "& .tabs2": {
    display: "flex",
    gap: "16px",
    alignSelf: "stretch",
    mr: "auto",
    "& button": {
      position: "relative",
      display: "inline-flex",
      alignItems: "center",
      gap: "6px",
      typography: "reading_side",
      fontWeight: 500,
      color: "text.secondary",
      whiteSpace: "nowrap",
      "&:hover": { color: "text.primary" },
      "&:focus-visible": { outlineOffset: "-4px" },
      [COARSE]: { minWidth: 44 },
    },
    "& [aria-selected='true']": {
      color: "text.primary",
      "&::after": {
        content: '""',
        position: "absolute",
        inset: "auto 0 0",
        height: 2,
        bgcolor: accent,
      },
    },
  },
  // A count beside a word.
  "& .nn": {
    ...tabular,
    typography: "label_sm",
    lineHeight: "16px",
    minWidth: 16,
    px: "4px",
    borderRadius: RADIUS.sm,
    bgcolor: "background.muted",
    color: "text.secondary",
    textAlign: "center",
  },
  "& .rawOn": {
    typography: "label_md",
    display: "inline-flex",
    alignItems: "center",
    gap: "4px",
    height: 24,
    px: "8px",
    border: "1px solid",
    borderColor: "border.default",
    borderRadius: RADIUS.md,
    whiteSpace: "nowrap",
    "&:hover": { bgcolor: "action.hover" },
    "& svg, & .iconify": { color: icon },
    [COARSE]: { height: 36 },
  },
  "& .press.rawOn": {
    border: "1px solid",
    borderColor: "border.default",
    px: "8px",
  },

  // One line of time over the words: a trace is as long as it took.
  "& .strip": {
    flex: "none",
    display: "flex",
    alignItems: "center",
    height: "calc(16px + var(--lanes) * 8px)",
    px: "16px",
    "& time": {
      ...tabular,
      flex: "none",
      typography: "s1",
      color: "text.tertiary",
    },
  },
  "& .axis": {
    position: "relative",
    flex: 1,
    height: "calc(var(--lanes) * 8px - 2px)",
    mx: "14px",
    "&::before": {
      content: '""',
      position: "absolute",
      inset: "2.5px -4px auto",
      height: "1px",
      bgcolor: "border.default",
    },
    "& button": {
      position: "absolute",
      top: "calc(var(--k) * 8px)",
      left: "var(--l)",
      width: "max(var(--w), 6px)",
      height: 6,
      ml: "-3px",
      borderRadius: "3px",
      bgcolor: mutedIcon,
      boxShadow: (theme) => `0 0 0 1.5px ${theme.palette.background.paper}`,
      "&::after": { content: '""', position: "absolute", inset: "-9px -3px" },
      "&:hover": { bgcolor: icon },
      "&[aria-pressed='true']": { bgcolor: "text.primary" },
      // The turn that broke; while one reads it, with a ring around it.
      "&.red, &.red:hover": { bgcolor: "status.danger.solid" },
      "&.red[aria-pressed='true']": {
        bgcolor: "status.danger.solid",
        boxShadow: ({ palette }) =>
          `0 0 0 1.5px ${palette.background.paper}, 0 0 0 3px ${palette.status.danger.solid}`,
      },
    },
    "& .has::before": {
      content: '""',
      position: "absolute",
      left: "50%",
      bottom: 9,
      width: 4,
      height: 4,
      ml: "-2px",
      borderRadius: "50%",
      bgcolor: accent,
    },
  },

  // The search: its colour is the accent, the reading keeps red and grey.
  "& .search": {
    display: "flex",
    alignItems: "center",
    gap: "2px",
    flex: "0 1 332px",
    minWidth: 0,
    height: 28,
    p: "0 2px 0 8px",
    border: "1px solid",
    borderColor: "border.default",
    borderRadius: RADIUS.md,
    "&:focus-within": focusRing,
    "& > svg, & > .iconify": { flex: "none", color: icon, mr: "4px" },
    "& input": {
      flex: 1,
      minWidth: 0,
      border: 0,
      p: 0,
      background: "none",
      color: "inherit",
      typography: "reading_side",
      caretColor: "var(--ds-accent-solid)",
      "&:focus-visible": { outline: "none" },
      "&::placeholder": { color: "text.tertiary", opacity: 1 },
    },
    "& .cnt": {
      ...tabular,
      flex: "none",
      px: "4px",
      typography: "s1",
      color: "text.tertiary",
    },
  },
  "& .reach": {
    flex: "none",
    display: "flex",
    flexWrap: "wrap",
    gap: "0 8px",
    p: "6px 16px 7px",
    typography: "s1",
    color: "text.secondary",
    ...line("Bottom"),
    "& .ref": { color: "text.primary", fontWeight: 500 },
  },
};

const columns = {
  "& .sheet": {
    flex: 1,
    minHeight: 0,
    overflow: "auto",
    overscrollBehavior: "contain",
  },
  "& .sheet.nothing": { gridTemplateColumns: "1fr !important" },
  "& .col": { p: "16px 16px 24px" },
  "&[data-wide]": {
    "& .sheet": {
      display: "grid",
      gridTemplateColumns: "368px minmax(0, 1fr)",
      overflow: "hidden",
    },
    "& .claim": {
      display: "flex",
      flexDirection: "column",
      minHeight: 0,
      overflow: "hidden",
      ...line("Right"),
    },
    "& .read": {
      flex: "1 1 auto",
      minHeight: 0,
      display: "flex",
      flexDirection: "column",
      overflow: "auto",
      overscrollBehavior: "contain",
      p: "20px 24px 12px",
      "& > *": { flex: "none" },
      "& > * + *": { mt: "20px" },
      "&[data-more]": goesOn,
    },
    "& .ways": {
      flex: "none",
      display: "block",
      position: "static",
      p: "12px 24px",
      ...line("Top"),
    },
    "& .talk": {
      flex: 1,
      minHeight: 0,
      overflowX: "hidden",
      overflowY: "auto",
      overscrollBehavior: "contain",
    },
    // The words are as wide as one reads well, 480 to 560; code, tables and
    // tool calls take the room there is.
    "& .main > *": {
      "--m": "clamp(480px, 100cqi - 112px, 560px)",
      "--l": "max(56px, calc(50cqi - var(--m) / 2))",
      "--r": "max(24px, calc(50cqi - var(--m) / 2 - 32px))",
    },
    "& .over, & .reach": { pl: "var(--l)", pr: "var(--r)" },
    "& .strip": { pl: "calc(var(--l) - 40px)", pr: "var(--r)" },
    "& .axis": { ml: "12px" },
    "& .col": {
      maxWidth: "calc(var(--m) + 112px)",
      mx: "auto",
      p: "8px 56px 40px",
    },
  },
  // Only the list of the turns scrolls; what stands above it stays.
  "&[data-wide] .read > .turns": {
    flex: "0 1 auto",
    display: "flex",
    flexDirection: "column",
    minHeight: "calc(34px + var(--n, 1) * 26px)",
    "& .lh": { flex: "none" },
    "& ol": {
      minHeight: 0,
      overflow: "auto",
      overscrollBehavior: "contain",
      m: "0 -16px 0 -8px",
      p: "2px 16px 2px 8px",
      "&[data-more]": goesOn,
    },
  },
  "&:not([data-wide])": {
    "& .claim": { border: 0 },
    "& .read, & .col": { maxWidth: 552, mx: "auto" },
    "& .read": { p: "6px 16px 0" },
    "& .ways, & .strip": { display: "none" },
    "& .strip.asked": { display: "flex" },
    "& .over, & .strip, & .reach": { width: "100%", maxWidth: 552, mx: "auto" },
    "& .over": { border: 0 },
    "& .over.finding": {
      position: "sticky",
      top: 0,
      zIndex: 5,
      bgcolor: "background.paper",
      "& .tabs2": { display: "none" },
      "& .search": { flex: 1 },
    },
    "& .over [data-find]": { display: "none" },
    "& .rail": { top: 0 },
    "& .over.finding ~ .talk .rail": { top: 40 },
  },
  // One column whose bar has the facts: the tabs are the first row under it.
  // The line of the claim takes no room of its own there, which would push
  // them away: at the beginning it stands beside them, and is the bar it is
  // elsewhere once one scrolls (`data-beside` and `data-top` are SessionBody's).
  "&:not([data-wide]):not([data-slim]) .claim[data-beside]": {
    "& .barroom, & .barwait": { display: "none" },
    "&[data-top] .stuck[data-barred]": {
      inset: "54px 0 auto",
      height: 40,
      justifyContent: "flex-end",
      background: "none",
      borderBottom: 0,
      pointerEvents: "none",
      "& .st, & .told": { pointerEvents: "auto" },
      "& .st": { maxWidth: 320 },
      "& .told": { inset: "40px 0 auto", pt: "8px" },
    },
    // The row says there too that raw text is on.
    "&[data-top][data-beside='raw'] .stuck[data-barred] .st": { mr: "72px" },
  },
  "& .actions": {
    display: "flex",
    flexWrap: "wrap",
    alignItems: "center",
    gap: "6px",
  },
};

const facts = {
  "& .read h3": { typography: "reading_side", fontWeight: 600 },
  "& .details h3, & .given h3": { mb: "4px" },
  "& .given h3 span": { fontWeight: 400, color: "text.tertiary" },
  "& .given dl": { m: 0, display: "grid", gap: 0 },
  "& .given .row": {
    display: "flex",
    gap: "8px",
    lineHeight: "22px",
    p: 0,
    "&:hover": { background: "none" },
  },
  "& .given dt": {
    ...cut,
    flex: "0 0 120px",
    fontWeight: 400,
    color: "text.tertiary",
  },
  "& .given dd": { minWidth: 0, color: "text.primary", fontWeight: 500 },
  "& .given .note1": {
    display: "block",
    fontWeight: 400,
    lineHeight: "18px",
    color: "text.secondary",
    whiteSpace: "pre-wrap",
  },
  // One column: the facts are one line that opens.
  "& .factline": {
    typography: "s1",
    ...tabular,
    display: "flex",
    alignItems: "center",
    gap: "6px",
    width: "100%",
    minHeight: 28,
    color: "text.secondary",
    "& svg, & .iconify": { flex: "none", color: icon },
    "& > span": { ...cut, minWidth: 0 },
  },
  "&:not([data-wide]) .given": { p: "4px 0 8px" },
  // Where the bar has no room for the facts they are this line; where it has,
  // the line would say them twice. It stays where people answered labels: in
  // one column their answers stand in it alone.
  "&[data-slim] .bar .fline": { display: "none" },
  "&:not([data-slim]) .slim:not([open]):not(:has(.given))": {
    display: "none",
  },
  "& .slim": {
    pb: "4px",
    "& > summary": { listStyle: "none", cursor: "pointer" },
    "& > summary::-webkit-details-marker": { display: "none" },
    "&[open] > summary > .iconify": { transform: "rotate(90deg)" },
  },
};

/** The exact values, also in the box under the bar, which lies in a layer of
 * its own outside the screen. */
export const detailsSx = {
  m: 0,
  display: "grid",
  typography: "reading_side",
  "& > div": {
    display: "flex",
    alignItems: "center",
    gap: "8px",
    minWidth: 0,
    lineHeight: "24px",
  },
  "& dt": { ...cut, flex: "0 0 84px", m: 0, color: "text.tertiary" },
  "& dd": {
    ...tabular,
    flex: 1,
    minWidth: 0,
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    m: 0,
    pr: "18px",
    color: "text.primary",
  },
  // Each can be selected, and a click copies it.
  "& .val": {
    position: "relative",
    font: "inherit",
    fontVariantNumeric: "inherit",
    letterSpacing: "inherit",
    textAlign: "left",
    color: "inherit",
    background: "none",
    border: 0,
    cursor: "pointer",
    display: "inline-flex",
    alignItems: "center",
    minWidth: 28,
    minHeight: 24,
    ml: "-6px",
    p: "0 6px",
    borderRadius: RADIUS.sm,
    userSelect: "text",
    "& > span": {
      minWidth: 0,
      lineHeight: "18px",
      py: "3px",
      overflowWrap: "anywhere",
    },
    "& svg, & .iconify": {
      position: "absolute",
      left: "100%",
      ml: "2px",
      color: icon,
      opacity: 0,
    },
    "&:hover": { bgcolor: "action.hover" },
    "&:hover svg, &:focus-visible svg, &:hover .iconify, &:focus-visible .iconify":
      { opacity: 1 },
    "&:focus-visible": {
      outline: "2px solid",
      outlineColor: "border.focus",
      outlineOffset: "2px",
    },
    [COARSE]: { minHeight: 36 },
  },
  "& .there": { color: icon, width: 24, height: 24, borderRadius: RADIUS.sm },
};

// The label form: the product's kinds of label, one card each. One colour
// says "chosen", whatever the answer means.
const chosen = {
  borderColor: accent,
  bgcolor: "var(--ds-accent-subtle)",
  color: "var(--ds-accent-fg)",
};
const form = {
  "& .ann": {
    "& .anh": {
      display: "flex",
      alignItems: "center",
      justifyContent: "space-between",
      minHeight: 28,
      mr: "-8px",
      "& h2": { typography: "title_md" },
      "& .MuiIconButton-root": {
        width: 28,
        height: 28,
        color: strongIcon,
        borderRadius: RADIUS.md,
      },
    },
    "& .read > .lead2": { mt: 0, color: "text.secondary" },
    "& .read > .fields": { mt: "12px" },
    "& .read > .add": { mt: "8px", ml: "-6px", alignSelf: "flex-start" },
    "& .kept1": {
      ...tabular,
      typography: "s1",
      ml: "auto",
      color: "text.tertiary",
      "& .ref": { color: "text.primary", fontWeight: 500 },
    },
  },
  // A fieldset, so that all of it can be switched off; it looks like none.
  "& .fields": {
    display: "grid",
    gap: "8px",
    m: 0,
    p: 0,
    border: 0,
    minWidth: 0,
  },
  "& .field": {
    p: "10px 12px 12px",
    border: "1px solid",
    borderColor: "border.default",
    borderRadius: RADIUS.md,
    "&:focus-visible, &:focus-within": { outline: "none", ...focusRing },
    "&:focus:not(:focus-visible)": {
      borderColor: "border.default",
      boxShadow: "none",
    },
    "& .about1": { typography: "s1", color: "text.tertiary", mb: "6px" },
    "& kbd": { visibility: "hidden" },
    "&:focus-visible kbd": { visibility: "visible" },
    "& .failed": {
      typography: "s1",
      display: "flex",
      alignItems: "center",
      gap: "6px",
      mt: "8px",
      color: "status.danger.fg",
      "& .ref": { color: "text.primary", fontWeight: 500 },
    },
    [COARSE]: { "& kbd": { display: "none" } },
  },
  "& .field .asked": {
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    minHeight: 24,
    typography: "reading_side",
    fontWeight: 600,
    "& .text": { mr: "-6px", fontWeight: 400 },
  },
  "& .stars": {
    display: "flex",
    flexWrap: "wrap",
    gap: "2px",
    ml: "-7px",
    "& button": {
      position: "relative",
      display: "grid",
      justifyItems: "center",
      width: 32,
      py: "6px",
      borderRadius: RADIUS.sm,
      color: mutedIcon,
      "&:hover": { bgcolor: "action.hover" },
    },
    "& .on, & .on:hover": { color: accent },
    "& kbd": { position: "absolute", top: "100%", mt: "-2px" },
  },
  "& .field.starred:focus-visible": { pb: "22px" },
  "& .yesno": {
    display: "flex",
    gap: "8px",
    "& button": {
      display: "flex",
      alignItems: "center",
      gap: "6px",
      height: 32,
      px: "10px",
      border: "1px solid",
      borderColor: "border.default",
      borderRadius: RADIUS.sm,
      typography: "label_md",
      color: "text.secondary",
      "&:hover": { bgcolor: "action.hover" },
    },
    "& button.on": chosen,
  },
  "& .opts": {
    display: "grid",
    gap: "2px",
    mx: "-6px",
    "& button": {
      display: "flex",
      alignItems: "center",
      gap: "8px",
      minHeight: 28,
      px: "6px",
      borderRadius: RADIUS.sm,
      "&:hover": { bgcolor: "action.hover" },
      [COARSE]: { minHeight: 36 },
    },
    "& kbd": { ml: "auto" },
    "& .dot": {
      flex: "none",
      display: "grid",
      placeItems: "center",
      width: 14,
      height: 14,
      border: "1px solid",
      borderColor: "border.strong",
      borderRadius: "50%",
    },
    "& .box": { borderRadius: RADIUS.sm },
    "& [aria-checked='true']": { bgcolor: "var(--ds-accent-subtle)" },
    "& [aria-checked='true'] .dot": {
      border: "4px solid",
      borderColor: accent,
    },
    "& [aria-checked='true'] .box": {
      border: 0,
      bgcolor: accent,
      color: "var(--ds-accent-on-solid)",
    },
  },
  "& .field textarea, & .field input": {
    display: "block",
    width: "100%",
    p: "6px 8px",
    border: "1px solid",
    borderColor: "border.default",
    borderRadius: RADIUS.sm,
    bgcolor: "background.paper",
    color: "inherit",
    typography: "s1",
    fontFamily: "inherit",
    resize: "vertical",
    "&:focus-visible": { outline: "none", borderColor: "border.focus" },
    "&::placeholder": { color: "text.tertiary", opacity: 1 },
  },
  "& .field .notes1": { mt: "8px" },
  "& .field .number1": { width: 96, ...tabular },
  // In one column the form is a sheet from below: the words stay above it.
  "&:not([data-wide]) .ann": {
    position: "absolute",
    zIndex: 8,
    inset: "auto 0 0",
    maxHeight: "66%",
    display: "flex",
    flexDirection: "column",
    bgcolor: "background.paper",
    borderTop: "1px solid",
    borderTopColor: "border.default",
    boxShadow: (theme) => theme.customShadows?.dialog,
    "& .read": {
      flex: 1,
      minHeight: 0,
      width: "100%",
      overflow: "auto",
      p: "8px 16px 12px",
    },
    "& .ways": { display: "block", p: "10px 16px", ...line("Top") },
    "& .field": { py: "6px 8px" },
  },
};

const evals = {
  "& .evh": { typography: "reading_side", fontWeight: 600 },
  "& .evs + .evh": { mt: "20px" },
  "& .evs": {
    display: "grid",
    "& > li": {
      display: "grid",
      gridTemplateColumns: "minmax(0, 1fr) auto",
      gap: "4px 12px",
      alignItems: "baseline",
      py: "14px",
      "& > p": { gridColumn: "1 / -1" },
      "& > b": { typography: "reading_side", fontWeight: 500 },
    },
    "& > li:first-of-type": { pt: "4px" },
    "& > li + li": line("Top"),
  },
  "& .evh + .evs > li:first-of-type": { pt: "8px" },
  "& .en": {
    display: "flex",
    gap: "12px",
    justifyContent: "space-between",
    alignItems: "baseline",
    "& b": { typography: "reading_side", fontWeight: 500 },
    "& > :last-child": { flex: "none" },
  },
  "& .said": {
    display: "inline-flex",
    alignItems: "center",
    gap: "6px",
    typography: "s1",
  },
  "& .evs .dim": { typography: "s1", color: "text.tertiary" },
  "& .er": { color: "text.secondary", whiteSpace: "pre-wrap" },
  "& .evat": { typography: "s1", color: "text.tertiary" },
};

const states = {
  "& .gone": {
    display: "grid",
    justifyItems: "start",
    gap: "10px",
    maxWidth: 480,
    pt: "12px",
    typography: "reading",
    "& p": { color: "text.secondary" },
    "& .lead": { fontWeight: 600, color: "text.primary" },
  },
  // Turns that are not loaded, between two stretches.
  "& .hole": {
    display: "flex",
    alignItems: "center",
    gap: "8px",
    mb: "24px",
    py: "10px",
    borderTop: "1px solid",
    borderBottom: "1px solid",
    borderColor: "border.subtle",
    color: "text.secondary",
    "& .ref": { color: "text.primary", fontWeight: 500 },
  },
  "& .more1": { minHeight: 140, "& .ask": { mb: "14px" } },
  "& .fail": {
    py: "12px",
    color: "text.secondary",
    "& .ref": { color: "text.primary", fontWeight: 500 },
  },
  "& .waiting": {
    "& .ask": {
      display: "flex",
      justifyContent: "flex-end",
      m: "6px 0 18px",
    },
    "& .sk + .sk": { mt: "10px" },
    "& .sk + .ask": { mt: "28px" },
    "& .headline": { height: 20, display: "flex", alignItems: "center" },
    "& .sk + .headline": { mt: "28px" },
  },
  "& .sk": {
    display: "block",
    borderRadius: RADIUS.sm,
    bgcolor: "background.muted",
  },
  "& .bubble": { width: 260, height: 38, borderRadius: RADIUS.xl },
  "& .turns .greylines": {
    overflow: "hidden",
    "& .sk": { height: 10, m: "5px 0 5px 28px" },
    "& > div": { py: "3px" },
  },
};

// Its edge is pulled, as the trace drawer's.
const grip = {
  "& .grip": {
    position: "absolute",
    zIndex: 10,
    inset: "0 auto 0 -4px",
    width: 8,
    cursor: "col-resize",
    touchAction: "none",
    "&::after": {
      content: '""',
      position: "absolute",
      inset: "0 3px",
      transition: `background-color ${fast}`,
    },
    "&:hover::after, &:active::after, &:focus-visible::after": {
      bgcolor: "border.focus",
    },
    "&:focus-visible": { outline: "none" },
  },
};

const media = {
  [LOW]: {
    display: "block",
    overflow: "auto",
    "& .sheet": { display: "block !important", overflow: "visible" },
    "& .main": { display: "block" },
    "& .talk, & .claim, & .read, & .turns ol": {
      overflow: "visible !important",
    },
  },
  [CONTRAST]: {
    "& .axis button": { background: "CanvasText" },
    "& .axis .red": { outline: "2px solid" },
    "& .tabs2 [aria-selected='true']::after": { background: "Highlight" },
    "& .on, & .opts [aria-checked='true']": {
      outline: "1px solid",
      outlineOffset: "-1px",
    },
  },
};

export const screenSx = {
  ...frame,
  ...bar,
  ...head,
  ...columns,
  ...facts,
  ...form,
  ...evals,
  ...states,
  ...grip,
  ...media,
};

/** A key as it is drawn wherever one is named. */
export const kbdSx = {
  display: "inline-grid",
  placeItems: "center",
  minWidth: 16,
  height: 16,
  px: "4px",
  border: "1px solid",
  borderColor: "border.default",
  borderRadius: RADIUS.sm,
  bgcolor: "background.paper",
  color: "text.secondary",
  typography: "label_sm",
  fontFamily: "inherit",
};
