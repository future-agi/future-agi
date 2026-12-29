// How the words of a conversation look, and the list of its turns, as one
// sheet on the screen's root: a long conversation has thousands of small
// elements, and one sheet costs the same for all of them. Four sizes of text
// (title 18/25, reading 14/22, side 12/18, small 11/16), and every colour a
// token. What stands around the words has a sheet of its own, and so has what
// is said of them.
//
// `data-wide` on the root: two columns, by the screen's own width.
// `data-tight`: a screen narrower than 440 px.
// `data-lit` on a quote and its letter: the pointer or the focus is on one of
// the two. `data-flash`: a jump just ended there. Sizes are in pixels.

const icon = "var(--ds-icon-default)";
const strongIcon = "var(--ds-icon-strong)";
const fast = "var(--ds-duration-fast)";
const RADIUS = { sm: "4px", md: "6px", lg: "8px", xl: "12px" };
const tabular = { fontVariantNumeric: "tabular-nums" };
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
// A larger place to press than what is seen.
const spread = (inset) => ({
  content: '""',
  position: "absolute",
  inset,
});
// A flat line around a box that takes no room of its own; never a shadow.
const ring = (width, color) => `0 0 0 ${width} ${color}`;
const COARSE = "@media (pointer: coarse)";
const CALM = "@media (prefers-reduced-motion: reduce)";
const CONTRAST = "@media (forced-colors: active)";

const frame = {
  position: "relative",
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
  // What one copies is what was said: not the letters, the heads of the turns
  // and the buttons. Where words are folded a sign says so.
  "& .fn, & .th, & .what, & .cmp, & .foot, & .later, & .more, & .folded, & .md-codehead, & .talk .sr":
    { userSelect: "none" },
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
  // A word that leads somewhere in the conversation.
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
  // Quiet words to press: Open trace, Show replies, Remove.
  "& .text": {
    typography: "label_md",
    height: 24,
    px: "6px",
    borderRadius: RADIUS.sm,
    color: "text.secondary",
    whiteSpace: "nowrap",
    textDecoration: "none",
    display: "inline-flex",
    alignItems: "center",
    gap: "4px",
    "& > svg, & > .iconify": { flex: "none" },
    "&:hover": { color: "text.primary", bgcolor: "action.hover" },
    "&[aria-pressed='true']": {
      bgcolor: "action.selected",
      color: "text.primary",
    },
    [COARSE]: { minHeight: 36 },
  },
  "& .press.text": { px: "6px" },
  // Only an icon.
  "& .ib": {
    flex: "none",
    display: "inline-grid",
    placeItems: "center",
    width: 24,
    height: 24,
    borderRadius: RADIUS.md,
    color: icon,
    "&:hover": { color: strongIcon, bgcolor: "action.hover" },
    [COARSE]: { width: 36, height: 36 },
  },
  // Everything folded: an arrow that points at what is inside, down when it
  // is open, then its name.
  "& .more": {
    typography: "label_md",
    display: "inline-flex",
    alignItems: "center",
    gap: "4px",
    minHeight: 24,
    pr: "6px",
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
  // A result beside a name.
  "& .chip": {
    display: "inline-flex",
    alignItems: "center",
    height: 18,
    px: "4px",
    borderRadius: RADIUS.sm,
    typography: "label_sm",
    whiteSpace: "nowrap",
    boxShadow: (theme) => `inset 0 0 0 1px ${theme.palette.border.default}`,
    color: "text.secondary",
  },
};

const under = (color, px) =>
  `linear-gradient(to top, ${color} ${px}px, transparent ${px}px)`;

// The mark: an underline and a letter. Red and filled only for what broke; an
// outline for every other quote. What is searched for has the accent.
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
  // A name or a number that is also said elsewhere: the thinnest line, no
  // tint, here and there, until one of the two is pointed at.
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
      backgroundImage: (theme) => under(theme.palette.status.danger.solid, 1.5),
    },
    "&.red[data-lit]": {
      backgroundImage: (theme) => under(theme.palette.status.danger.solid, 2.5),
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
  // What stands between backquotes.
  "& .tk": {
    fontFamily: "inherit",
    fontSize: "0.92em",
    p: "1px 3px",
    borderRadius: RADIUS.sm,
    bgcolor: "background.muted",
  },
  "& .hit": {
    color: "inherit",
    bgcolor: "var(--ds-accent-subtle)",
    boxShadow: ring("1px", "var(--ds-accent-border)"),
    borderRadius: "2px",
    "&[data-active='true']": {
      bgcolor: "var(--ds-accent-border)",
      boxShadow: ring("1.5px", "var(--ds-accent-solid)"),
    },
  },
  "@keyframes reader-flash": {
    from: { backgroundColor: "var(--ds-bg-pressed)" },
  },
  "& [data-flash]": {
    animation: "reader-flash 900ms var(--ds-easing-exit)",
  },
  // A whole turn or reply is too large for that.
  "& .turn[data-flash], & .reply[data-flash]": { animation: "none" },
};

// The turns in the user's own words: number, words, letter, and at the right
// end what is known of each.
const turnLines = {
  "& .lh": {
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    gap: "8px",
    minHeight: 28,
    "& h3": { typography: "reading_side", fontWeight: 600 },
  },
  "& .fh": {
    typography: "s1",
    display: "inline-flex",
    alignItems: "center",
    gap: "3px",
    color: "text.tertiary",
  },
  "& .press.fh": {
    typography: "s1",
    fontWeight: 400,
    mr: "-6px",
    color: "text.tertiary",
    "&:hover": { color: "text.primary" },
  },
  "& .tl": {
    display: "flex",
    alignItems: "center",
    width: "calc(100% + 16px)",
    mx: "-8px",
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
    ...tabular,
    display: "flex",
    flex: "0 0 28px",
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
  "& .tl.miss .t, & .tl.miss .n": { color: "text.tertiary" },
  "& .tl.pick:hover, & .tl.pick:focus-visible": {
    boxShadow: (theme) => `inset 0 0 0 1px ${theme.palette.border.focus}`,
  },
  "& .tl.pf": {
    "& .n": { color: icon },
    "& .t": {
      typography: "s1",
      fontFamily: "var(--ds-font-mono)",
      lineHeight: "20px",
      color: "text.secondary",
    },
  },
  "& .tl.two": {
    alignItems: "flex-start",
    "& .n": { pt: "1px" },
    "& .t": { ...lines(2), whiteSpace: "normal", lineHeight: "19px" },
  },
  "& .ends": {
    flex: "none",
    display: "inline-flex",
    alignItems: "center",
    gap: "6px",
    ml: "auto",
    pl: "8px",
    typography: "s1",
  },
  "& .tl > .sq + .ends": { pl: "6px" },
  "& .fg": {
    ...tabular,
    minWidth: 40,
    textAlign: "right",
    color: "text.tertiary",
    "&.most": { fontWeight: 600, color: "text.primary" },
  },
  "& .bk": {
    fontWeight: 500,
    color: "text.tertiary",
    "&.red": { fontWeight: 600, color: "status.danger.fg" },
  },
  "& .fl": { display: "inline-grid", color: "status.warning.fg" },
  "& .hc": {
    ...tabular,
    typography: "label_sm",
    lineHeight: "16px",
    minWidth: 16,
    px: "4px",
    borderRadius: RADIUS.sm,
    bgcolor: "var(--ds-accent-subtle)",
    color: "var(--ds-accent-fg)",
    textAlign: "center",
  },
};

// One column: the same turns as numbers.
const rail = {
  "& .rail": {
    position: "sticky",
    top: 0,
    zIndex: 4,
    display: "flex",
    alignItems: "center",
    gap: "8px",
    height: 40,
    p: "0 10px 0 16px",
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
      ...tabular,
      display: "inline-flex",
      alignItems: "center",
      justifyContent: "center",
      gap: "4px",
      minWidth: 28,
      height: 28,
      px: "5px",
      borderRadius: RADIUS.md,
      typography: "reading_side",
      fontWeight: 500,
      color: "text.secondary",
      [COARSE]: { height: 36, minWidth: 36 },
    },
    "& ol button:has(.sq)": { px: "6px" },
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
    "& ol .has": {
      boxShadow: `inset ${ring("1px", "var(--ds-accent-border)")}`,
    },
    "& ol .pick": {
      boxShadow: (theme) => `inset 0 0 0 1px ${theme.palette.border.strong}`,
    },
    // "broke" is red only where something in that turn bears it out.
    "& em": { fontStyle: "normal" },
    "& .red .no1, & .red em": { color: "status.danger.fg", fontWeight: 600 },
    "& ol .sq": { width: 14, height: 14, lineHeight: "14px" },
  },
  "& .lab": { color: "text.tertiary" },
  "&:not([data-wide]) .rail": { px: "max(16px, calc(50% - 260px))" },
};

const words = {
  "& .turn": {
    position: "relative",
    pb: "30px",
    "&:has(> .reply:not(.open))": { pb: "16px" },
    // Its frame ends above the head of the next one.
    "&:focus-visible": { outline: "none" },
    "&:focus-visible::before": {
      ...spread("-6px -6px 8px"),
      border: "2px solid",
      borderColor: "border.focus",
      borderRadius: RADIUS.sm,
      pointerEvents: "none",
    },
    "& > * + *": { mt: "10px" },
    "& > .sr + *, & > .sr": { mt: 0 },
    "& > .th + *": { mt: "6px" },
    "& > .later + .th": { mt: "6px" },
  },
  // Where a turn begins: one quiet line, the same on every turn.
  "& .th": {
    display: "flex",
    alignItems: "center",
    gap: "8px",
    height: 20,
    color: "text.tertiary",
    [COARSE]: { height: 36 },
    "& b": {
      ...tabular,
      flex: "none",
      typography: "reading_side",
      fontWeight: 600,
      color: "text.primary",
    },
    "& .facts": {
      ...cut,
      ...tabular,
      flex: "0 1 auto",
      minWidth: 0,
      typography: "s1",
      "& span:not(:last-child)::after": { content: '"\\00a0·"' },
    },
    "& .acts": {
      flex: "none",
      display: "inline-flex",
      alignItems: "center",
      gap: "2px",
      ml: "auto",
      mr: "-6px",
    },
    "& .late": {
      display: "inline-flex",
      opacity: 0,
      transition: `opacity ${fast}`,
      [COARSE]: { opacity: 1 },
    },
    // The match one is on stands in the source of this turn, not in what one
    // reads of it.
    "&[data-now]": {
      borderRadius: RADIUS.sm,
      boxShadow: [
        ring("4px", "var(--ds-accent-subtle)"),
        ring("5px", "var(--ds-accent-border)"),
      ].join(", "),
    },
  },
  "& .turn:hover .late, & .turn:focus-within .late, & .turn:hover .cp, & .turn:focus-within .cp":
    { opacity: 1 },
  "& .cp": {
    position: "absolute",
    opacity: 0,
    transition: `opacity ${fast}`,
  },
  "& .say > .cp": { right: "100%", top: "7px", mr: "4px" },
  "& .reply > .cp": { left: "100%", top: "-1px", ml: "8px" },
  "& .mono": {
    typography: "reading_side",
    fontFamily: "var(--ds-font-mono)",
    py: "2px",
    overflowWrap: "anywhere",
    overflowX: "auto",
    overflowY: "hidden",
    scrollbarWidth: "none",
    "&[data-more]": goesOn,
    "&:focus-visible": { outlineOffset: "-2px" },
  },
  "& .own": {
    color: "text.secondary",
    "&.bad": {
      display: "flex",
      gap: "6px",
      "& > svg, & > .iconify": {
        flex: "none",
        mt: "2px",
        color: "status.warning.fg",
      },
    },
  },
  "& .some": { ...lines(5), typography: "reading", textAlign: "start" },
  "& .note, & .empty, & .later": { color: "text.tertiary" },
  "& .later": { typography: "s1", textAlign: "center" },
  "& .empty": { typography: "reading" },
  "& .say .empty": { lineHeight: "38px" },
  // A shortened preview in the place of the message.
  "& .pv": {
    display: "flex",
    gap: "6px",
    mt: "8px",
    color: "text.secondary",
    "& > svg, & > .iconify": {
      flex: "none",
      mt: "2px",
      color: "status.warning.fg",
    },
  },
  // Who speaks is told by form: the user in a bubble at the right, the agent
  // as plain text at the left.
  "& .ask": {
    display: "flex",
    flexDirection: "column",
    alignItems: "flex-end",
  },
  "& .say": {
    position: "relative",
    display: "flex",
    justifyContent: "flex-end",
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
    // As it was typed, sign for sign.
    "&.typed": {
      typography: "reading_side",
      fontFamily: "var(--ds-font-mono)",
      p: "10px 14px",
    },
    // What is cut out of its middle.
    "& .mid": {
      position: "relative",
      display: "flex",
      minHeight: 22,
      my: 0,
      whiteSpace: "normal",
      "&::after": spread("-2px 0"),
    },
    // Hidden until found works on a box, not on words in a line.
    "& .tucked": { display: "block" },
  },
  "& .reply": { position: "relative" },
  "& .here": { position: "relative", mb: "6px" },
  "& .what": {
    position: "relative",
    typography: "reading",
    fontWeight: 500,
    textWrap: "pretty",
    paddingInlineStart: "22px",
    "& > svg, & > .iconify": {
      position: "absolute",
      insetInlineStart: 0,
      top: "3px",
      color: "status.danger.fg",
    },
    "& strong": { fontWeight: 600, color: "status.danger.fg" },
  },
  "& .here.off .what": {
    fontWeight: 400,
    color: "text.secondary",
    "& > svg, & > .iconify": { color: strongIcon },
    "& strong": { fontWeight: 500, color: "text.secondary" },
  },
  "& .cmp": { color: "text.secondary", mt: "2px" },
  "& .here .cmp": { paddingInlineStart: "22px" },
  "& .reply > .cmp": { m: "0 0 6px" },
  // What came under the eye: a sign in the margin, and no letter.
  "& .soft .fn": { display: "none" },
  "& .sign": {
    position: "absolute",
    top: "3px",
    // One column has a margin of 16 px.
    left: "-16px",
    width: 16,
    height: 16,
    color: "status.danger.fg",
    // As the line itself: red only where something in the turn supports it.
    "&.off": { color: strongIcon },
    "&::after": spread("-5px"),
  },
  // The row of turns stands under the claim's line while that is there.
  "&:has(.stuck[data-on]) .rail": { top: 36 },
  "&[data-wide] .sign": { left: "-26px" },
  "& .raw": {
    typography: "reading_side",
    fontFamily: "var(--ds-font-mono)",
    whiteSpace: "pre-wrap",
  },
  "& .around": {
    typography: "reading",
    "& p": { textAlign: "start" },
    "& p + p": { mt: "6px" },
  },
  "& .some + .more, & .around + .more": { mt: "2px" },
  "& .foot": {
    display: "flex",
    alignItems: "center",
    flexWrap: "wrap",
    gap: "0 10px",
    minHeight: 24,
    mt: "8px !important",
  },
  "& .tev": { display: "flex", flexWrap: "wrap", gap: "4px" },
  "& .run": { pb: "14px" },
  "& .run + .run": { mt: "-8px" },
};

const folds = {
  "& .folded": {
    display: "flex",
    alignItems: "center",
    gap: "6px",
    width: "calc(100% + 16px)",
    mx: "-8px",
    my: 0,
    minHeight: 24,
    px: "8px",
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
  "& .press.folded": { px: "8px" },
  "& .press.folded.calls": {
    display: "inline-flex",
    width: "auto",
    "& .line": {
      display: "inline-flex",
      alignItems: "center",
      gap: "6px",
      "& svg, & .iconify": { flex: "none", color: icon },
    },
    "& .bad svg, & .bad .iconify": { color: "status.warning.fg" },
  },
  "& .called > * + *": { mt: "6px" },
  // The reply right above the turn it opened on: up to four lines where there
  // is room.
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
  "& .md ol": { listStyle: "decimal" },
  "& .md ul": { listStyle: "disc" },
  "& .md ul ul": { listStyle: "circle" },
  "& .md li.gap": { listStyle: "none", marginInlineStart: "-24px" },
  "& .gap .more": { my: "2px" },
  "& .tuck": { marginInline: "2px 6px", p: 0, verticalAlign: "baseline" },
  "& .md .tucked": { display: "inline-block" },
  "& .md .tucked:not([data-hide])": { display: "inline" },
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
    width: "auto",
    maxWidth: "calc(100cqi - 60px)",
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
      gap: "10px",
      p: "4px 10px",
      "&:focus-visible": { outlineOffset: "-2px" },
    },
  },
  "& .tools .head": {
    display: "flex",
    alignItems: "center",
    gap: "8px",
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
    "& pre + p": { mt: "8px" },
  },
  "&[data-tight]": {
    "& .args": { display: "none" },
    "& .got": { flex: "1 1 40%", minWidth: "40%", maxWidth: "none" },
    // On a phone every line of pasted code wraps at the width one sees, also
    // one that an arrow points into: no word of a quote stands out of sight.
    "& .mono > div": { minWidth: "0 !important" },
  },
};

const states = {
  "& .gone": {
    display: "grid",
    gap: "10px",
    justifyItems: "start",
    typography: "reading",
    maxWidth: 480,
    pt: "12px",
    "& p": { color: "text.secondary" },
    "& .lead": {
      typography: "reading",
      fontWeight: 600,
      letterSpacing: 0,
      color: "text.primary",
    },
  },
  "& .sk": {
    display: "block",
    borderRadius: RADIUS.sm,
    bgcolor: "background.muted",
  },
  // The next conversation is often there at once: grey lines only when it
  // takes a while.
  "@keyframes reader-late": { from: { visibility: "hidden" } },
  "& .late1": { animation: "reader-late 600ms step-end" },
};

// Two columns: arrows of folds hang in the margin, so their words start where
// all others do; code, tables and tool calls take the room there is.
const twoColumns = {
  "&[data-wide]": {
    "& .col .press.folded:not(.calls)": {
      marginInline: "-26px -8px",
      width: "calc(100% + 34px)",
    },
    "& .col .press.folded.calls": { ml: "-26px" },
    "& .col .gap .more, & .foot > .more:first-of-type, & .around + .more, & .some + .more":
      { marginInlineStart: "-18px" },
    "& .col .md": {
      display: "grid",
      gridTemplateColumns: "minmax(0, 1fr)",
      "& > *": { minWidth: 0 },
      "& > .md-code, & > .md-table": {
        justifySelf: "center",
        width: "max-content",
        mx: 0,
        maxWidth: "calc(100cqi - 48px)",
      },
      "& > .md-code": {
        minWidth: "calc(100% + 64px)",
        containerType: "normal",
      },
      "& > .md-table": { minWidth: "calc(100% + 22px)" },
    },
    "& .col .tools": {
      marginInline: "calc((100% - min(100cqi - 48px, 760px)) / 2)",
    },
    // The frame of a turn that holds one of these goes around it as well.
    "& .turn:has(.tools, .md-code, .md-table, .mono):focus-visible::before": {
      insetInline: "calc((100% - 100cqi + 24px) / 2)",
    },
    // Code a user pasted runs up to 200 px further to the left.
    "& .col .ask:has(.mono)": {
      marginInlineStart:
        "calc(-1 * clamp(0px, 50cqi - var(--m, 560px) / 2 - 56px, 200px))",
    },
    "& .ln.named, & .ln.whole": { maxWidth: "calc(100cqi - 74px)" },
  },
  "&:not([data-wide])": {
    "& .col .cp, & .th .late": { display: "none" },
  },
};

const media = {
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
    "& .hit": { background: "Highlight", color: "HighlightText" },
    "& .bub": { border: "1px solid" },
    "& .tl[aria-current], & .rail [aria-current]": {
      outline: "1px solid",
      outlineOffset: "-1px",
    },
  },
};

/** The mark and its letter, for the cards and lists outside the screen. */
export const markSx = marks;

export const readerSx = {
  ...frame,
  ...controls,
  ...marks,
  ...turnLines,
  ...rail,
  ...words,
  ...folds,
  ...tools,
  ...states,
  ...twoColumns,
  ...media,
};
