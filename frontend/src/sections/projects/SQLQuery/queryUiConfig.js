export const CONTROL_HEIGHT = 32;
// The view's one main action: purple in light theme, white in dark (DS decision D1).
export const PRIMARY_BUTTON_PROPS = {
  variant: "contained",
  color: "primary",
  size: "small",
};
export const PRIMARY_BUTTON_SX = {
  height: CONTROL_HEIGHT,
  typography: "s2",
  fontWeight: "fontWeightSemiBold",
  whiteSpace: "nowrap",
};
// Secondary actions: the theme's neutral outlined button.
export const ACTION_BUTTON_PROPS = { variant: "outlined", size: "small" };
export const ACTION_BUTTON_SX = {
  height: CONTROL_HEIGHT,
  typography: "s2",
  fontWeight: "fontWeightSemiBold",
  whiteSpace: "nowrap",
};

// warning.dark is too light for small text on white; read warnings from the
// darker step in light mode and the light step in dark mode.
export const warningText = (t) =>
  t.palette.mode === "dark"
    ? t.palette.warning.light
    : t.palette.warning.darker;

// Production disables ripples; keep a focused tab distinct from the selected
// one.
export const TAB_FOCUS_SX = {
  "&.Mui-focusVisible": {
    outline: "2px solid",
    outlineColor: "text.primary",
    outlineOffset: "-3px",
  },
};

export const META_TEXT_SX = {
  typography: "s3",
  color: "text.subtitle",
  fontVariantNumeric: "tabular-nums",
};

export const visibilityLabel = (visibility) =>
  visibility === "project" ? "Shared with project" : "Private";
export const visibilityIcon = (visibility) =>
  visibility === "project"
    ? "solar:users-group-rounded-linear"
    : "solar:lock-keyhole-minimalistic-linear";
