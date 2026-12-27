// How the reader looks once people judged its reading, beside its own sheet
// (readerStyles). Sizes are in pixels.
//
// `data-wrong` on the root: by the newest word the reading is wrong; its title
// and sentence step back. `data-quiet`: its red is not the best knowledge any
// more, so its marks take the outline every other quote has. One rule for the
// whole drawer but the list of conversations, whose rows are others'.

const icon = "var(--ds-icon-default)";
const strongIcon = "var(--ds-icon-strong)";
const ring = (theme) =>
  `inset 0 0 0 1px ${icon}, 0 0 0 2px ${theme.palette.background.paper}, 0 0 0 3px ${theme.palette.status.neutral.solid}`;
const COARSE = "@media (pointer: coarse)";
const CONTRAST = "@media (forced-colors: active)";

const outlined = {
  "& .q.red, & .q.red[data-lit]": {
    bgcolor: "action.selected",
    textDecorationColor: icon,
    textDecorationThickness: "1px",
  },
  "& .q.red[data-lit]": { bgcolor: "action.focus" },
  "& .tl .q.red": { background: "none" },
  "& tr.q.red": {
    background: "none",
    "& td, & th, &[data-lit] td, &[data-lit] th": {
      bgcolor: "action.selected",
      boxShadow: `inset 0 -1px 0 ${icon}`,
    },
  },
  "& .sq.red": {
    background: "none",
    color: "text.secondary",
    boxShadow: `inset 0 0 0 1px ${icon}`,
  },
  "& .fn:hover .sq.red, & .fn[data-lit] .sq.red": { boxShadow: ring },
  "& .here:not(.said) .what": {
    fontWeight: 400,
    color: "text.secondary",
    "& > svg, & > .iconify": { color: strongIcon },
    "& strong": { fontWeight: 500, color: "text.secondary" },
  },
  "& .tl.bare.red:not(.said), & .tl.bare.red:not(.said) .n": {
    color: "text.secondary",
  },
  [CONTRAST]: {
    "& .q.red, & .q.red[data-lit]": {
      background: "Canvas",
      textDecorationColor: "CanvasText",
      textDecorationThickness: "1px",
    },
    "& .sq.red": {
      background: "Canvas",
      color: "CanvasText",
      forcedColorAdjust: "auto",
    },
  },
};

export const verdictSx = {
  // Who says so, and Right or Wrong at the end of the same line.
  "& .review": {
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    gap: "12px",
    minHeight: 26,
    mt: "8px",
    "& .state": {
      flex: "0 1 auto",
      minWidth: 0,
      mt: 0,
      overflow: "hidden",
      whiteSpace: "pre",
      "& > span": { flex: "none" },
      // A long name gives way, what was said of the reading does not.
      "& > bdi": {
        flex: "0 1 auto",
        minWidth: 0,
        overflow: "hidden",
        textOverflow: "ellipsis",
      },
      "&:focus-visible": { outlineOffset: "-2px" },
      "&.wrong": { color: "text.primary", fontWeight: 500 },
    },
    "& .pair": { flex: "none" },
    [COARSE]: {
      "& .MuiToggleButton-root": { height: 36, px: "14px" },
    },
  },
  "& .told .review": { mt: "12px" },
  // One press more: where it really broke.
  "& .put": { gap: "4px", color: "text.primary" },
  "& .here > .put": {
    position: "absolute",
    top: "-1px",
    insetInlineEnd: "-6px",
    // Higher to touch, in the middle of the same line.
    [COARSE]: { top: "-7px" },
  },
  "& .here:has(> .put) .what": { paddingInlineEnd: "118px" },
  "& .foot > .put:first-of-type": { marginInlineStart: "-6px" },
  "& .list .lh > div": { fontVariantNumeric: "tabular-nums" },
  "&[data-wrong]": {
    "& .claim h2, & .claim .why, & .told .why, & .st": {
      color: "text.secondary",
    },
  },
  "&[data-quiet] .sheet": outlined,
  "&[data-quiet] .stuck": outlined,
  [CONTRAST]: {
    "& .pair": { border: "1px solid" },
    "& .pair .Mui-selected": {
      outline: "1px solid",
      outlineOffset: "-1px",
    },
  },
};
