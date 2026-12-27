// The frame of ConversationReader, which goes with it once the one session
// screen takes its place: the bar, the two columns and the room of the words,
// in the sizes that screen has. Sizes are in pixels.

const icon = "var(--ds-icon-default)";
const strongIcon = "var(--ds-icon-strong)";
const line = (side) => ({
  [`border${side}`]: "1px solid",
  [`border${side}Color`]: "border.subtle",
});
const below = (() => {
  const fade = "linear-gradient(black calc(100% - 20px), transparent)";
  return { maskImage: fade, WebkitMaskImage: fade };
})();
const RADIUS = "6px";

export const hostSx = {
  height: "100%",
  display: "flex",
  flexDirection: "column",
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
    "& .MuiIconButton-root": { width: 28, height: 28, color: strongIcon },
  },
  "& .press.nth": {
    typography: "label_md",
    fontVariantNumeric: "tabular-nums",
    display: "inline-flex",
    alignItems: "center",
    gap: "4px",
    flex: "none",
    height: 28,
    px: "8px",
    borderRadius: RADIUS,
    bgcolor: "background.muted",
    whiteSpace: "nowrap",
    "& .only": { fontWeight: 400, color: "text.secondary" },
    "& svg, & .iconify": { color: icon },
  },
  "& .topic": {
    flex: 1,
    minWidth: 0,
    overflow: "hidden",
    whiteSpace: "nowrap",
    textOverflow: "ellipsis",
    color: "text.tertiary",
  },
  "& .sheet": {
    flex: 1,
    minHeight: 0,
    overflow: "auto",
    overscrollBehavior: "contain",
    overflowAnchor: "none",
  },
  "& .col": { p: "16px 16px 24px" },
  "& .actions": { display: "flex", flexWrap: "wrap", gap: "6px" },
  "& .over": {
    flex: "none",
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    height: 40,
    px: "16px",
    ...line("Bottom"),
    "& .head1": { fontWeight: 500 },
  },
  "& .barroom, & .barwait": { height: 36 },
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
    },
    "& .read > .turns": {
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
        "&[data-more]": below,
      },
    },
    "& .ways": { flex: "none", p: "12px 24px", ...line("Top") },
    "& .main": {
      display: "flex",
      flexDirection: "column",
      minWidth: 0,
      minHeight: 0,
      containerType: "inline-size",
    },
    "& .main > *": { "--m": "clamp(480px, 100cqi - 112px, 560px)" },
    "& .over": {
      pl: "max(56px, calc(50cqi - var(--m) / 2))",
      pr: "max(24px, calc(50cqi - var(--m) / 2 - 32px))",
    },
    "& .talk": {
      flex: 1,
      minHeight: 0,
      overflowX: "hidden",
      overflowY: "auto",
      overscrollBehavior: "contain",
      overflowAnchor: "none",
    },
    "& .col": {
      maxWidth: "calc(var(--m) + 112px)",
      mx: "auto",
      p: "8px 56px 40px",
    },
  },
  "&:not([data-wide])": {
    "& .read, & .col": { maxWidth: 552, mx: "auto" },
    "& .read": { p: "6px 16px 0" },
    "& .over": { display: "none" },
    "& .claimed": { py: "10px" },
  },
};
