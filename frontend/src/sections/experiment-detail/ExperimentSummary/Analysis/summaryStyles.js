// Shared text styles of the compare Summary.

// The low-sample note: the warning text colour of the theme. The pale
// `warning.light` is a faint tint in dark mode, so it is not used for text.
export const LOW_SAMPLE_SX = {
  color: (theme) => theme.palette.warning.dark,
};

// Links inside the cards ("More about these numbers", "Show failing rows"):
// the product's link colour in both themes, underlined on hover.
export const LINK_SX = {
  color: (theme) => theme.palette.text.link,
  textDecorationColor: (theme) => theme.palette.text.link,
};

export const TABLE_SX = {
  // One grid for every metric table: the same fixed columns, so Mean, Trials
  // and Difference sit at the same x on every card.
  tableLayout: "fixed",
  "& td, & th": { height: 40, py: 0, borderColor: "divider" },
  "& th": { fontWeight: 600, color: "text.secondary" },
  "& th:not(:first-of-type), & td:not(:first-of-type)": {
    textAlign: "right",
    fontVariantNumeric: "tabular-nums",
  },
};
// Widths of the metric tables' columns: Run is capped (a long name gets an
// ellipsis and its full name on hover) and the numeric columns share the rest.
export const METRIC_COLS = ["320px", "auto", "auto", "auto"];
