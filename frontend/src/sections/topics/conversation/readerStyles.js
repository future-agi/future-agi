// How the conversation reader looks, as one sheet on its root: a long
// conversation has thousands of small elements, and one sheet costs the same
// for all of them. Four sizes of text (title 18/25, reading 14/22, side
// 12/18, small 11/16), and every colour a token.
//
// `data-wide` on the root: two columns, by the drawer's own width.
// `data-tight`: a drawer narrower than 440 px.
// `data-lit` on a quote and its letter: the pointer or the focus is on one of
// the two. `data-flash`: a jump just ended there.

// Spacing numbers here are steps of 8 px: a conversation is read, not
// scanned, so it does not take the denser steps of the theme (`onGrid`).

const icon = "var(--ds-icon-default)";
const strongIcon = "var(--ds-icon-strong)";
const fast = "var(--ds-duration-fast)";
const RADIUS = { sm: "4px", md: "6px", lg: "8px", xl: "12px" };
const cut = {
  overflow: "hidden",
  whiteSpace: "nowrap",
  textOverflow: "ellipsis",
};
const lines = (n) => ({
  display: "-webkit-box",
  WebkitLineClamp: n,
  WebkitBoxOrient: "vertical",
  overflow: "hidden",
});
// A box that goes on to the right fades there.
const fade = "linear-gradient(to right, black calc(100% - 32px), transparent)";
const goesOn = { maskImage: fade, WebkitMaskImage: fade };
// One that goes on above and below, by so much.
const faded = (top, bottom) => {
  const both = `linear-gradient(transparent, black ${top}, black calc(100% - ${bottom}), transparent)`;
  return { maskImage: both, WebkitMaskImage: both };
};
const SPACED = new Set(
  "p px py pt pb pl pr m mx my mt mb ml mr gap".split(" "),
);
const onGrid = (sx) =>
  Object.fromEntries(
    Object.entries(sx).map(([key, value]) => {
      if (typeof value === "number" && SPACED.has(key)) {
        return [key, `${value * 8}px`];
      }
      return [key, value && typeof value === "object" ? onGrid(value) : value];
    }),
  );
// What lies over the words: the claim opened in place, the list as a sheet.
const floating = (theme) => theme.customShadows?.dropdown;
// A larger place to press than what is seen.
const spread = (inset) => ({
  content: '""',
  position: "absolute",
  inset,
});
const COARSE = "@media (pointer: coarse)";
// A window this low (400 % zoom): the bars scroll away with the page.
const LOW = "@media (max-height: 480px)";
const CALM = "@media (prefers-reduced-motion: reduce)";
const CONTRAST = "@media (forced-colors: active)";

const frame = {
  position: "relative",
  height: "100%",
  display: "flex",
  flexDirection: "column",
  overflowWrap: "anywhere",
  typography: "reading_side",
  color: "text.primary",
  "& p, & h2, & h3, & h4, & ol, & ul, & dl, & dd, & dt, & pre": {
    m: 0,
    p: 0,
  },
  "& ol, & ul": { listStyle: "none" },
  "& i": { fontStyle: "normal" },
  // A bare button; the product's own keep their letters.
  "& .press": {
    font: "inherit",
    letterSpacing: "inherit",
    textAlign: "inherit",
    color: "inherit",
    background: "none",
    border: 0,
    p: 0,
    cursor: "pointer",
  },
  "& [hidden]:not([hidden='until-found'])": { display: "none !important" },
  "& [hidden='until-found']": {
    m: "0 !important",
    p: "0 !important",
    border: "0 !important",
  },
  // As a list item it would keep the line of its number.
  "& li[hidden='until-found']": { display: "block" },
  "& :focus": { outline: "none" },
  "& :focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: "2px",
    borderRadius: RADIUS.sm,
  },
  "& .talk:focus-visible, & .sheet:focus-visible": { outline: "none" },
  "& .sr": {
    position: "absolute",
    // In pixels: a bare 1 is 100 % here.
    width: "1px",
    height: "1px",
    overflow: "hidden",
    clipPath: "inset(50%)",
    whiteSpace: "nowrap",
  },
  // What one copies is what was said: not the letters, the numbers of the
  // turns, the buttons and the heads of the reader. Where words are folded a
  // sign says so.
  "& .fn, & .no, & .foot, & .allrow, & .more, & .folded, & .md-codehead": {
    userSelect: "none",
  },
  "& .skips": {
    position: "absolute",
    width: "1px",
    height: "1px",
    overflow: "hidden",
    clipPath: "inset(50%)",
    whiteSpace: "pre",
    userSelect: "text",
  },
};

const controls = {
  // A word that leads somewhere in the conversation, or to Observe.
  "& .ref": {
    position: "relative",
    color: "inherit",
    textDecoration: "underline",
    textDecorationColor: (theme) => theme.palette.border.strong,
    textUnderlineOffset: "3px",
    "&::after": spread("-4px -2px"),
    "&:hover": { textDecorationColor: "currentColor" },
    [COARSE]: { "&::after": { inset: "-10px -6px" } },
  },
  // Quiet words to press: Raw, Copy link, Show replies.
  "& .text": {
    typography: "label_md",
    height: 24,
    px: 0.75,
    borderRadius: RADIUS.sm,
    color: "text.secondary",
    whiteSpace: "nowrap",
    textDecoration: "none",
    display: "inline-flex",
    alignItems: "center",
    gap: 0.5,
    "& > svg, & > .iconify": { flex: "none" },
    "&:hover": { color: "text.primary", bgcolor: "action.hover" },
    "&[aria-pressed='true']": {
      bgcolor: "action.selected",
      color: "text.primary",
    },
    [COARSE]: { minHeight: 36 },
  },
  // Everything folded: an arrow that points at what is inside, down when it
  // is open, then its name.
  "& .more": {
    typography: "label_md",
    display: "inline-flex",
    alignItems: "center",
    gap: 0.5,
    minHeight: 24,
    pr: 0.75,
    color: "text.secondary",
    "&:hover": {
      color: "text.primary",
      textDecoration: "underline",
      textUnderlineOffset: "3px",
    },
    "& svg, & .iconify": { color: icon, flex: "none" },
    [COARSE]: { minHeight: 36 },
  },
  "& .arrow": { transition: `transform ${fast}` },
  "& [aria-expanded='true'] > .arrow": { transform: "rotate(90deg)" },
};

const under = (color, px) =>
  `linear-gradient(to top, ${color} ${px}px, transparent ${px}px)`;

// The mark: an underline and a letter. Red and filled only for what broke; an
// outline for every other quote.
const marks = {
  "& .q": {
    bgcolor: "action.selected",
    color: "inherit",
    textDecoration: "underline",
    textDecorationColor: icon,
    textDecorationThickness: "1px",
    textUnderlineOffset: "4px",
    textDecorationSkipInk: "none",
    py: "1px",
    px: 0,
    borderRadius: "2px",
    transition: "background-color var(--ds-duration-base)",
    boxDecorationBreak: "clone",
    WebkitBoxDecorationBreak: "clone",
  },
  "& .q[data-v]": { cursor: "pointer" },
  "& .q.red": {
    bgcolor: "status.danger.bg",
    textDecorationColor: (theme) => theme.palette.status.danger.solid,
    textDecorationThickness: "1.5px",
  },
  // A name or a number the sentence holds: the thinnest line, no tint, here
  // and there, until one of the two is pointed at.
  "& .q.door": {
    background: "none",
    cursor: "inherit",
    textDecorationColor: (theme) => theme.palette.border.strong,
  },
  "& .press.door": {
    textDecoration: "underline",
    textDecorationColor: (theme) => theme.palette.border.strong,
    textUnderlineOffset: "4px",
    borderRadius: "2px",
    "&:hover, &[data-lit]": {
      bgcolor: "action.selected",
      textDecorationColor: "currentColor",
    },
  },
  "& .q[data-lit], & .q.door[data-lit]": { bgcolor: "action.focus" },
  "& .q.red[data-lit]": {
    bgcolor: "status.danger.bg",
    textDecorationThickness: "2.5px",
  },
  // A row of a table is marked in one piece, its line under all of it.
  "& tr.q": {
    textDecoration: "none",
    backgroundImage: under(icon, 1),
    "&.red": {
      backgroundImage: (theme) =>
        under(theme.palette.status.danger.solid, 1.5),
    },
    "&.red[data-lit]": {
      backgroundImage: (theme) =>
        under(theme.palette.status.danger.solid, 2.5),
    },
  },
  "& .glue": { whiteSpace: "nowrap" },
  "& .fn": {
    position: "relative",
    display: "inline-block",
    verticalAlign: "1px",
    marginInline: "5px 1px",
    "&::after": spread("-5px -4px"),
    [COARSE]: { "&::after": { inset: "-10px" } },
  },
  "& .sq": {
    flex: "none",
    display: "inline-grid",
    placeItems: "center",
    width: 16,
    height: 16,
    borderRadius: RADIUS.sm,
    boxShadow: `inset 0 0 0 1px ${icon}`,
    color: "text.secondary",
    typography: "label_sm",
    fontWeight: 600,
    lineHeight: "16px",
    textDecoration: "none",
  },
  "& .sq.red": {
    bgcolor: "status.danger.solid",
    color: "status.danger.onSolid",
    boxShadow: "none",
  },
  "& .fn:hover .sq, & .fn[data-lit] .sq": {
    boxShadow: (theme) =>
      `inset 0 0 0 1px ${icon}, 0 0 0 2px ${theme.palette.background.paper}, 0 0 0 3px ${theme.palette.status.neutral.solid}`,
  },
  "& .fn:hover .sq.red, & .fn[data-lit] .sq.red": {
    boxShadow: (theme) =>
      `0 0 0 2px ${theme.palette.background.paper}, 0 0 0 3px ${theme.palette.status.danger.solid}`,
  },
  "@keyframes reader-flash": {
    from: { backgroundColor: "var(--ds-bg-pressed)" },
  },
  "& [data-flash]": {
    animation: "reader-flash 900ms var(--ds-easing-exit)",
  },
};

const bar = {
  "& .bar": {
    position: "relative",
    zIndex: 6,
    flex: "none",
    display: "flex",
    alignItems: "center",
    gap: 0.75,
    height: 48,
    pl: 2,
    pr: 1.5,
    borderBottom: "1px solid",
    borderBottomColor: "border.subtle",
    bgcolor: "background.paper",
    "& .MuiIconButton-root": {
      width: 28,
      height: 28,
      color: strongIcon,
      flex: "none",
    },
    "& .MuiButton-root, & .MuiButton-root .iconify": { flex: "none" },
    [COARSE]: {
      // The theme's own least height for touch would fill the bar.
      "& .MuiButton-root, & .nth": { height: 36, minHeight: 36 },
      "& .MuiIconButton-root": { width: 36, height: 36 },
    },
  },
  "& .nth": {
    typography: "label_md",
    display: "inline-flex",
    alignItems: "center",
    gap: 0.5,
    height: 28,
    px: 1,
    borderRadius: RADIUS.md,
    fontVariantNumeric: "tabular-nums",
    whiteSpace: "nowrap",
    "&:hover": { bgcolor: "action.hover" },
    "& svg, & .iconify": { color: icon },
  },
  "& .topic": {
    ...cut,
    flex: 1,
    minWidth: 0,
    color: "text.tertiary",
  },
  "&[data-wide] .bar": { gap: 1, px: 2 },
  "&[data-wide] .topic": { pl: 0.5 },
  // Its room stays, its words go; where there is no room the counter gives way
  // before the buttons do.
  "&[data-tight] .bar": { gap: 0.5 },
  "&[data-tight] .topic": { visibility: "hidden" },
  "&[data-tight] .nth": {
    minWidth: 0,
    px: 0.5,
    "& > span": { ...cut, minWidth: 0 },
  },
};

const claim = {
  "& .sheet": {
    flex: 1,
    minHeight: 0,
    overflow: "auto",
    overscrollBehavior: "contain",
    // What opens above the words is put back by hand, once.
    overflowAnchor: "none",
  },
  "& .read": { p: "16px 16px 12px" },
  "& h2": { typography: "title_md", textWrap: "balance" },
  "& .why": { typography: "reading", mt: 0.75, textWrap: "pretty" },
  // Of one that was not read nothing else is said.
  "& .why.alone": { pb: 1.5 },
  "& .nums": {
    whiteSpace: "nowrap",
    [COARSE]: { "& .fn": { marginInlineStart: "20px" } },
  },
  "& .state": {
    typography: "s1",
    color: "text.tertiary",
    display: "flex",
    alignItems: "center",
    minHeight: 26,
    mt: 1,
  },
  "& .audit": {
    mt: 1.25,
    display: "grid",
    gap: 0.5,
    fontWeight: 500,
    "& li": { display: "flex", gap: 0.75 },
    "& svg, & .iconify": { flex: "none", mt: "2px", color: strongIcon },
  },
  // None of the quotes is in the text: that comes first, and the claim steps
  // back.
  "& .none": {
    mt: 0.75,
    display: "flex",
    gap: 0.75,
    fontWeight: 500,
    "& svg, & .iconify": { flex: "none", mt: "2px", color: strongIcon },
  },
  "&[data-unfounded]": {
    "& .claim h2, & .why, & .st": { color: "text.secondary" },
  },
  "& dl": { mt: 1.5, display: "grid", gap: 0.75 },
  "& dt, & dd": { display: "inline" },
  "& dt": { fontWeight: 500, marginInlineEnd: "2px" },
  "& dd": { color: "text.secondary" },
  "& dd strong": { fontWeight: 500, color: "text.primary" },
  "& .facts": {
    typography: "s1",
    color: "text.tertiary",
    fontVariantNumeric: "tabular-nums",
    "& span": { whiteSpace: "nowrap" },
    "& p > span:not(:last-child)::after": { content: '"\\00a0·"' },
    // A long name of a model or a prompt gives way, how many more there are
    // does not.
    "& .about": {
      display: "inline-flex",
      maxWidth: "100%",
      verticalAlign: "bottom",
      "& > :first-of-type": { ...cut, minWidth: 0 },
      "& > :not(:first-of-type)": { flex: "none", whiteSpace: "pre" },
    },
  },
  "& .read > .facts": { mt: 1.75 },
  "& .actions": {
    display: "flex",
    flexWrap: "wrap",
    alignItems: "center",
    gap: 0.75,
    "& .quietly:not(.Mui-disabled)": { color: "text.secondary" },
  },
  "& .moved": {
    my: -0.5,
    display: "flex",
    gap: 1.5,
    alignItems: "baseline",
    justifyContent: "space-between",
    width: "100%",
    color: "text.secondary",
    "& > span": { display: "grid", minWidth: 0 },
    "& .tn": cut,
    "& .ref": {
      flex: "none",
      whiteSpace: "nowrap",
      color: "text.primary",
      fontWeight: 500,
    },
  },
};

// The turns in the user's own words: number, words, letter.
const turnLines = {
  "& .lh": {
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    gap: 1,
    minHeight: 28,
    "& h3": { typography: "reading_side", fontWeight: 600 },
  },
  "& .tl": {
    display: "flex",
    alignItems: "center",
    width: "calc(100% + 16px)",
    mx: -1,
    my: 0,
    p: "3px 8px",
    typography: "reading_side",
    lineHeight: "20px",
    borderRadius: RADIUS.md,
    [COARSE]: { minHeight: 36 },
  },
  "& .press.tl": { p: "3px 8px" },
  "& .press.tl:hover, & .tl[data-lit], & .tl:has([data-lit])": {
    bgcolor: "action.hover",
  },
  "& .tl[aria-current]": { bgcolor: "action.selected" },
  "& .tl:focus-visible": { outlineOffset: "-2px", borderRadius: RADIUS.md },
  "& .tl .n": {
    display: "flex",
    flex: "0 0 28px",
    fontVariantNumeric: "tabular-nums",
    color: "text.tertiary",
  },
  "& .far .tl .n": { flexBasis: "34px" },
  "& .tl[aria-current] .n": { color: "text.primary", fontWeight: 600 },
  "& .tl .t": {
    ...cut,
    flex: "0 1 auto",
    minWidth: 0,
    textAlign: "left",
    unicodeBidi: "plaintext",
  },
  "& .tl > .sq": { marginInlineStart: "6px" },
  "& .tl .q": { textUnderlineOffset: "3px", p: 0 },
  "& .tl .q:not(.red)": { background: "none" },
  "& .press.tl.qt": { py: "2px" },
  "& .tl.skip": { color: "text.tertiary" },
  "& .tl.dim .t": { color: "text.secondary" },
  "& .tl.bare, & .tl.bare .n": { color: "text.secondary", fontWeight: 500 },
  "& .tl.bare.red, & .tl.bare.red .n": { color: "status.danger.fg" },
  "& .tl.two": {
    alignItems: "flex-start",
    "& .n": { pt: "1px" },
    "& .t": { ...lines(2), whiteSpace: "normal", lineHeight: "19px" },
  },
};

// One column: the same turns as numbers, and the claim's title in a thin bar
// once the claim has scrolled away. The bar appears where the numbers stick,
// so nothing jumps.
const oneColumn = {
  "& .rail": {
    position: "sticky",
    top: 36,
    zIndex: 4,
    display: "flex",
    alignItems: "center",
    gap: 1,
    height: 40,
    pl: 2,
    pr: 1.25,
    bgcolor: "background.paper",
    borderBottom: "1px solid",
    borderBottomColor: "border.subtle",
    [COARSE]: { height: 44 },
    "& ol": {
      flex: 1,
      minWidth: 0,
      display: "flex",
      gap: "2px",
      overflow: "hidden",
      p: "4px 3px",
      my: 0,
      mx: "-3px",
    },
    "& li": { flex: "none", display: "flex" },
    "& ol button": {
      display: "inline-flex",
      alignItems: "center",
      justifyContent: "center",
      gap: 0.5,
      minWidth: 28,
      height: 28,
      px: "5px",
      borderRadius: RADIUS.md,
      typography: "reading_side",
      fontWeight: 500,
      fontVariantNumeric: "tabular-nums",
      color: "text.secondary",
      [COARSE]: { height: 36, minWidth: 36 },
    },
    "& ol button:has(.sq)": { px: 0.75 },
    "& ol button:hover": { bgcolor: "action.hover" },
    "& ol button[aria-current]": {
      bgcolor: "action.selected",
      color: "text.primary",
    },
    "& ol button:focus-visible": {
      outlineOffset: 0,
      borderRadius: RADIUS.md,
    },
    "& ol button.skip": { minWidth: 24, p: 0, color: "text.tertiary" },
    "& .red .no1, & .red em": {
      color: "status.danger.fg",
      fontWeight: 600,
      fontStyle: "normal",
    },
    "& ol .sq": { width: 14, height: 14, lineHeight: "14px" },
    "& .miss": {
      width: 20,
      textAlign: "center",
      lineHeight: "26px",
      color: "text.tertiary",
    },
  },
  "& .lab": { color: "text.tertiary" },
  "& .stuck": {
    position: "absolute",
    zIndex: 5,
    inset: "48px 0 auto",
    height: 36,
    display: "flex",
    alignItems: "center",
    pl: 2,
    pr: 1.5,
    bgcolor: "background.paper",
    visibility: "hidden",
    "&[data-on]": { visibility: "visible" },
  },
  "& .st": {
    flex: "0 1 auto",
    minWidth: 0,
    display: "flex",
    alignItems: "center",
    gap: 0.5,
    height: 28,
    typography: "reading_side",
    fontWeight: 600,
    "& span": cut,
    "& svg, & .iconify": { flex: "none", color: icon },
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
    boxShadow: floating,
    clipPath: "inset(0 0 -40px)",
    "& .why": { mt: 0 },
    "& .state": { mt: 1.5 },
  },
  "&:not([data-wide])": {
    "& .read, & .col": { maxWidth: 552, mx: "auto" },
    "& .told > *": { maxWidth: 520, mx: "auto" },
    "& .rail, & .stuck": { px: "max(16px, calc(50% - 260px))" },
    "&[data-one] .rail": { display: "none" },
    "& .claim": {
      borderBottom: "1px solid",
      borderBottomColor: "border.subtle",
    },
  },
};

const words = {
  "& .col": { p: "12px 16px 24px" },
  "& .turn": {
    position: "relative",
    pb: "28px",
    "&:not(:has(.foot))": { pb: 2 },
    "&:has(> .reply:not(.open))": { pb: 1.5 },
    "&:focus-visible": { outlineOffset: "6px" },
    "& > * + *": { mt: "10px" },
    "& > .sr + *": { mt: 0 },
  },
  "& .no": {
    position: "relative",
    flex: "none",
    display: "flex",
    gap: 0.75,
    whiteSpace: "nowrap",
    color: "text.tertiary",
    typography: "s1",
    lineHeight: "38px",
    fontVariantNumeric: "tabular-nums",
    "& b": {
      typography: "reading_side",
      fontWeight: 600,
      lineHeight: "inherit",
      color: "text.secondary",
    },
    "& .quiet": {
      position: "absolute",
      right: "100%",
      mr: 0.75,
      opacity: 0,
      transition: `opacity ${fast}`,
    },
  },
  "& .turn:hover .quiet, & .turn:focus-within .quiet": { opacity: 1 },
  "& .turn > .no": { lineHeight: "18px" },
  // One column has no margin beside the number: the time stands under it, or
  // after it where nothing the user said follows.
  "&:not([data-wide]) .say > .no .quiet": {
    // Below the number, moved in where that is narrower than a time.
    left: "max(-12px, calc(100% - 31px))",
    right: "auto",
    top: 26,
    mr: 0,
    lineHeight: "14px",
  },
  "&:not([data-wide]) .turn > .no .quiet": {
    left: "100%",
    right: "auto",
    ml: 0.75,
    mr: 0,
  },
  "& .allrow": {
    position: "relative",
    zIndex: 1,
    display: "flex",
    justifyContent: "flex-end",
    height: 24,
    m: "-32px -6px 8px 0",
    "&.first": { mt: 0 },
  },
  "& .mono": {
    typography: "reading_side",
    fontFamily: "var(--ds-font-mono)",
    py: "2px",
    whiteSpace: "pre",
    overflowWrap: "normal",
    overflowX: "auto",
    overflowY: "hidden",
    scrollbarWidth: "none",
    "&[data-more]": goesOn,
    "&:focus-visible": { outlineOffset: "-2px" },
  },
  "& .own": { color: "text.secondary" },
  "& .some": { ...lines(5), typography: "reading", textAlign: "start" },
  "& .note, & .empty, & .later": { color: "text.tertiary" },
  "& .later": { typography: "s1", textAlign: "center" },
  "& .empty": { typography: "reading" },
  "& .say .empty": { lineHeight: "38px" },
  // Who speaks is told by form: the user in a bubble at the right, the agent
  // as plain text at the left.
  "& .ask": {
    display: "flex",
    flexDirection: "column",
    alignItems: "flex-end",
    "& > .more": { display: "none" },
    "&[data-long] > .more": { display: "inline-flex" },
  },
  "& .say": {
    display: "flex",
    justifyContent: "flex-end",
    gap: 1.25,
    maxWidth: "100%",
  },
  "& .bub": {
    minWidth: 0,
    p: "8px 14px",
    borderRadius: RADIUS.xl,
    bgcolor: "background.muted",
    typography: "reading",
    textAlign: "start",
    whiteSpace: "pre-wrap",
  },
  // Cut: the part that matters, moved there by its scroll, without its empty
  // lines, and above it the first line where that part begins further in.
  "& .ask[data-cut]": {
    "& .blank": { display: "none" },
    "& .win": { maxHeight: "calc(var(--rows) * 22px)", overflow: "hidden" },
    "&[data-off] .bub::before": {
      content: 'attr(data-first) " …"',
      display: "block",
      ...cut,
      color: "text.secondary",
    },
    "&[data-off] .win": {
      maxHeight: "calc((var(--rows) - 1) * 22px)",
      ...faded("6px", "0px"),
    },
    "&[data-goes-on] .win": faded("0px", "26px"),
    "&[data-off][data-goes-on] .win": faded("6px", "26px"),
  },
  "& .here": { position: "relative", mb: 0.75 },
  "& .what": {
    position: "relative",
    typography: "reading",
    fontWeight: 500,
    textWrap: "pretty",
    paddingInlineStart: "22px",
    "& svg, & .iconify": {
      position: "absolute",
      insetInlineStart: 0,
      top: "3px",
      color: "status.danger.fg",
    },
    "& strong": { fontWeight: 600, color: "status.danger.fg" },
  },
  "& .here.off .what": {
    "& svg, & .iconify": { color: strongIcon },
    "& strong": { color: "text.primary" },
  },
  "& .cmp": {
    position: "relative",
    color: "text.secondary",
    mt: "2px",
    paddingInlineStart: "22px",
    "&.ok": { color: "text.primary", fontWeight: 500 },
    "& > svg, & > .iconify": {
      position: "absolute",
      insetInlineStart: "1px",
      top: "2px",
      color: strongIcon,
    },
  },
  "& .reply > .cmp": { m: "0 0 6px" },
  "& .raw": {
    typography: "reading",
    fontFamily: "inherit",
    whiteSpace: "pre-wrap",
  },
  "& .around": {
    typography: "reading",
    "& p": { textAlign: "start" },
    "& p + p": { mt: 0.75 },
  },
  "& .some + .more, & .around + .more": { mt: "2px" },
  "& .foot": {
    display: "flex",
    alignItems: "center",
    flexWrap: "wrap",
    gap: "0 10px",
    minHeight: 24,
    mt: "6px !important",
  },
  "& .acts": {
    display: "inline-flex",
    gap: "2px",
    opacity: 0,
    transition: `opacity ${fast}`,
    [COARSE]: { opacity: 1 },
  },
  "& .turn:hover .acts, & .turn:focus-within .acts": { opacity: 1 },
  "& .col > .note": { pb: 2.5 },
  "& .run": { pb: 1.75 },
  "& .run + .run": { mt: -1 },
};

const folds = {
  "& .folded": {
    display: "flex",
    alignItems: "center",
    gap: 0.75,
    width: "calc(100% + 16px)",
    mx: -1,
    my: 0,
    minHeight: 24,
    px: 1,
    borderRadius: RADIUS.md,
    color: "text.secondary",
    typography: "reading_side",
    "&:hover": { bgcolor: "action.hover", color: "text.primary" },
    "&:focus-visible": { outlineOffset: "-2px", borderRadius: RADIUS.md },
    "& > svg, & > .iconify": { flex: "none", color: icon },
    "& .line": { ...cut, flex: "0 1 auto", minWidth: 0 },
    "& .size": {
      flex: "none",
      marginInlineStart: "auto",
      paddingInlineStart: "6px",
      color: "text.tertiary",
      typography: "s1",
    },
    [COARSE]: { minHeight: 40 },
  },
  "& .press.folded": { px: 1 },
  // The reply right before the break: up to four lines where there is room.
  "& .press.folded.prior": {
    alignItems: "flex-start",
    py: "3px",
    "& .line": {
      ...lines("var(--lead, 1)"),
      whiteSpace: "normal",
      textOverflow: "clip",
    },
    "& > svg, & > .iconify": { mt: "3px" },
    "& .size": { pt: "1px" },
  },
  "& .turn > .reply:not(.open) > .folded": { mt: -0.75 },
  "& .md ol": { listStyle: "decimal" },
  "& .md ul": { listStyle: "disc" },
  "& .md ul ul": { listStyle: "circle" },
  "& .md li.gap": { listStyle: "none", marginInlineStart: "-24px" },
  "& .gap .more": { my: "2px" },
  "& .tuck": { marginInline: "2px 6px", p: 0, verticalAlign: "baseline" },
  "& .tucked": { display: "inline-block" },
  "& .tucked:not([data-hide])": { display: "inline" },
  "& .seg": { display: "block" },
  "& .more.lines": {
    position: "sticky",
    left: 0,
    p: "0 6px 0 16px",
    whiteSpace: "normal",
    fontFamily: "fontFamily",
  },
  "& pre[data-numbered] .more.lines": { pl: "34px" },
  // The line the user named and one that is quoted are read whole: they wrap
  // where others run on, and stay when those are scrolled sideways.
  "& .ln.named, & .ln.whole": {
    position: "sticky",
    left: 0,
    width: "calc(100cqi - 24px)",
    whiteSpace: "pre-wrap",
  },
  "& .ln.named": { bgcolor: "action.selected" },
  "& pre[data-numbered] .ln.named, & pre[data-numbered] .ln.whole": {
    pl: "calc(var(--n) + 24px)",
    textIndent: "calc(-1 * (var(--n) + 24px))",
    "&::before": { position: "static", background: "none", boxShadow: "none" },
  },
};

const tools = {
  "& .tools": {
    border: "1px solid",
    borderColor: "border.default",
    borderRadius: RADIUS.md,
    overflow: "hidden",
    "& > .tool + .tool, & > .more + .tool, & > .tool + .more": {
      borderTop: "1px solid",
      borderTopColor: "border.subtle",
    },
    "& > .more": {
      width: "100%",
      gap: 1.25,
      p: "4px 10px",
      "&:focus-visible": { outlineOffset: "-2px" },
    },
  },
  "& .head": {
    display: "flex",
    alignItems: "center",
    gap: 1,
    width: "100%",
    minHeight: 32,
    p: "6px 10px",
    "&:hover": { bgcolor: "action.hover" },
    "&:focus-visible": { outlineOffset: "-2px", borderRadius: RADIUS.md },
    "& > svg, & > .iconify": { flex: "none", color: icon },
    "&[aria-expanded='true'] > .chevron": { transform: "rotate(180deg)" },
    "& code": {
      ...cut,
      flex: "0 1 auto",
      minWidth: 0,
      typography: "reading_side",
      fontFamily: "var(--ds-font-mono)",
    },
  },
  "& .args": { ...cut, flex: "1 1 0", minWidth: 0, color: "text.tertiary" },
  // The result never gives way: only the input shrinks, then the name.
  "& .got": {
    ...cut,
    flex: "0 0 auto",
    maxWidth: "60%",
    textAlign: "end",
    color: "text.secondary",
  },
  "& .bad .head > .kind": { color: "status.warning.fg" },
  "& .proof .got": { color: "text.primary", fontWeight: 500 },
  "& .io": {
    p: "8px 12px 12px",
    borderTop: "1px solid",
    borderTopColor: "border.subtle",
    bgcolor: "background.subtle",
    "& p": { typography: "label_md", color: "text.tertiary" },
    "& pre": {
      typography: "reading_side",
      fontFamily: "var(--ds-font-mono)",
      maxHeight: 260,
      overflow: "auto",
      whiteSpace: "pre-wrap",
      "&:focus-visible": { outlineOffset: "-2px" },
    },
    "& pre + p": { mt: 1 },
  },
  "&[data-tight]": {
    "& .args": { display: "none" },
    "& .got": { flex: "1 1 40%", minWidth: "40%", maxWidth: "none" },
  },
};

const states = {
  "& .end": {
    display: "flex",
    flexDirection: "column",
    alignItems: "flex-start",
    gap: 1.75,
    color: "text.tertiary",
    "& .claimed": { display: "grid", gap: 1.75 },
    "& .MuiButton-root": { maxWidth: "100%" },
    "& > .MuiButton-root": { height: 32 },
    "& .nx": { ...cut, minWidth: 0 },
  },
  "& .gone": {
    display: "grid",
    gap: 1.25,
    justifyItems: "start",
    typography: "reading",
    maxWidth: 480,
    pt: 1.5,
    "& p": { color: "text.secondary" },
    "& .lead": {
      typography: "reading",
      fontWeight: 600,
      letterSpacing: 0,
      color: "text.primary",
    },
    "& + .end": { mt: "28px" },
  },
  "& .kept": {
    display: "grid",
    gap: 1.5,
    mt: 0.5,
    "& li": { display: "grid", gridTemplateColumns: "28px 1fr" },
    "& .sq": { mt: "3px" },
    "& .dim": { typography: "s1", color: "text.tertiary", ml: 0.75 },
  },
  "& .sk": {
    display: "block",
    borderRadius: RADIUS.sm,
    bgcolor: "background.muted",
  },
  // The next conversation is often there at once: grey lines only when it
  // takes a while.
  "@keyframes reader-late": { from: { visibility: "hidden" } },
  "& .late": { animation: "reader-late 600ms step-end" },
  "& .wait > .sk + .sk": { mt: 1.25 },
  "& .turns .wait > .sk": { m: "0 0 14px 28px" },
  "& .bubble": { width: 260, height: 38, borderRadius: RADIUS.xl },
  "& .col.wait .ask": { mb: "18px" },
  "& .col.wait .sk + .ask": { mt: "28px" },
};

// The conversations of the topic: in the place of the claim, or a sheet over
// the words in one column.
const list = {
  "& .list": {
    position: "absolute",
    zIndex: 9,
    top: 42,
    left: 16,
    right: 16,
    p: 1,
    maxHeight: "min(520px, 72vh)",
    overflow: "auto",
    borderRadius: RADIUS.lg,
    bgcolor: "background.overlay",
    boxShadow: floating,
    // Its head stays while the rows scroll under it; a row that is brought
    // into sight stops below it.
    "& .lh": {
      position: "sticky",
      zIndex: 1,
      top: "-8px",
      m: "-8px -8px 0",
      p: "8px 8px 4px 16px",
      bgcolor: "inherit",
      color: "text.secondary",
      typography: "label_md",
    },
    // All of them, or those that ended badly.
    "& .which": {
      position: "sticky",
      zIndex: 1,
      top: "-8px",
      m: "-8px -8px 0",
      p: "10px 8px 0 14px",
      minHeight: 38,
      bgcolor: "inherit",
    },
    // A pixel over each other: at a zoom of 125 % the two leave a gap.
    "& .which + .lh": { top: "29px", m: "-1px -8px 0", pt: "5px" },
    "& .row": { scrollMarginBlock: "84px 8px" },
    "& .edge": { display: "flex", justifyContent: "center", py: 0.5 },
  },
  "&[data-wide] .list": {
    top: 48,
    left: 0,
    right: "auto",
    bottom: 0,
    width: 368,
    maxHeight: "none",
    p: "12px 12px 24px",
    borderRadius: 0,
    boxShadow: "none",
    bgcolor: "background.paper",
    borderRight: "1px solid",
    borderRightColor: "border.subtle",
    "& .lh": { top: "-12px", m: "-12px -12px 0", p: "12px 12px 4px 20px" },
    "& .which": { top: "-12px", m: "-12px -12px 0", p: "12px 12px 0 18px" },
    "& .which + .lh": { top: "25px", m: "-1px -12px 0", pt: "5px" },
  },
};

/** One row of a list of conversations: its name, how it ended, what the user
 * asked and the words that broke. The row in sight is open: its sentence
 * stands in the place of what was asked, which one sees beside the list. */
export const rowSx = onGrid({
  "& .row": {
    display: "grid",
    gridTemplateColumns: "minmax(0, 1fr) auto",
    gap: "1px 10px",
    width: "100%",
    p: 1,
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
    "&[aria-current] .s": { ...lines(2), whiteSpace: "normal" },
    "&[aria-current] .t": { whiteSpace: "normal" },
  },
});

/** The mark and its letter, for the cards and lists outside the reader. */
export const markSx = onGrid(marks);

const twoColumns = {
  "&[data-wide]": {
    "& .sheet": {
      display: "grid",
      gridTemplateColumns: "368px minmax(0, 1fr)",
      overflow: "hidden",
    },
    "& .sheet.bare": { gridTemplateColumns: "1fr" },
    "& .claim": {
      display: "flex",
      flexDirection: "column",
      overflow: "auto",
      borderRight: "1px solid",
      borderRightColor: "border.subtle",
      overscrollBehavior: "contain",
    },
    "& .read": { flex: "1 0 auto", p: "24px 24px 20px" },
    "& .turns": { mt: 2.5 },
    "& .ways": {
      display: "grid",
      position: "sticky",
      bottom: 0,
      p: "12px 24px",
      bgcolor: "background.paper",
      borderTop: "1px solid",
      borderTopColor: "border.subtle",
    },
    // The claim runs on under the row at its foot: a soft edge says so.
    "& .claim[data-on] > .ways::before": {
      content: '""',
      position: "absolute",
      inset: "-25px 0 auto",
      height: 24,
      background: (theme) =>
        `linear-gradient(transparent, ${theme.palette.background.paper})`,
      pointerEvents: "none",
    },
    "& .ways .quietly": { ml: "auto", mr: -1, px: 1 },
    "& .talk": {
      overflow: "auto",
      overscrollBehavior: "contain",
      overflowAnchor: "none",
    },
    // What was scrolled under the bar fades out there, as the claim does above
    // its foot, for a line cut in half looks like a mistake.
    "& .talk[data-under]::before": {
      content: '""',
      display: "block",
      position: "sticky",
      zIndex: 3,
      top: 0,
      height: 28,
      mb: "-28px",
      background: (theme) =>
        `linear-gradient(${theme.palette.background.paper} 6px, transparent)`,
      pointerEvents: "none",
    },
    "& .col": { maxWidth: 592, p: "20px 56px 32px" },
    // The arrow of a fold hangs in the margin, so its words start where all
    // others do.
    "& .col .press.folded": {
      marginInline: "-26px -8px",
      width: "calc(100% + 34px)",
    },
    "& .col .gap .more, & .foot > .more:first-of-type, & .around + .more, & .some + .more":
      { marginInlineStart: "-18px" },
    // Code and tool calls take part of the margin: their icons and numbers
    // hang in it, their words start near the text.
    "& .col .md > .md-code, & .col .tools": { marginInline: "-32px" },
    "& .col .md > .md-table": { marginInline: "-11px -32px" },
  },
};

const media = {
  [LOW]: {
    display: "block",
    overflow: "auto",
    "& .sheet": { display: "block !important", overflow: "visible" },
    "& .talk, & .claim": { overflow: "visible" },
    "& .rail, & .ways": { position: "static" },
    "& .stuck": { display: "none" },
    "& .ways": { borderBottom: "1px solid", borderColor: "border.subtle" },
  },
  [CALM]: {
    "& *, & *::before": {
      animation: "none !important",
      transition: "none !important",
    },
  },
  // Contrast themes: the system's own colours, filled against outline and
  // thick against thin.
  [CONTRAST]: {
    "& .q, & .q.red": {
      background: "Canvas",
      color: "CanvasText",
      textDecorationColor: "CanvasText",
    },
    "& .q.red": { textDecorationThickness: "3px" },
    "& tr.q td, & tr.q th": { borderBottom: "1px solid" },
    "& tr.q.red td, & tr.q.red th": { borderBottomWidth: "3px" },
    "& .sq": { border: "1px solid" },
    "& .sq.red": {
      background: "CanvasText",
      color: "Canvas",
      forcedColorAdjust: "none",
    },
    "& .bub": { border: "1px solid" },
    "& .tl[aria-current], & .rail [aria-current], & .row[aria-current]": {
      outline: "1px solid",
      outlineOffset: "-1px",
    },
  },
};

export const readerSx = onGrid({
  ...frame,
  ...controls,
  ...marks,
  ...bar,
  ...claim,
  ...turnLines,
  ...oneColumn,
  ...words,
  ...folds,
  ...tools,
  ...states,
  ...list,
  ...rowSx,
  ...twoColumns,
  ...media,
});
