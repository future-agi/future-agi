import { alpha } from "@mui/material/styles";
import { chipClasses } from "@mui/material/Chip";

// ----------------------------------------------------------------------

const COLORS = ["primary", "secondary", "info", "success", "warning", "error"];

// Future AGI Design System badges and tags: 20px (small) / 24px (medium),
// 12px at 500, radius.sm. Status colours are a tint with darker text, never a
// solid fill or a coloured outline. Purple is kept for the main action, so
// primary/secondary chips render neutral.
const STATUS = {
  info: "info",
  success: "success",
  warning: "warning",
  error: "danger",
};

// ----------------------------------------------------------------------

// Themes built without the design-system palette (tests, isolated previews)
// fall back to MUI's own status colours.
function statusPalette(theme) {
  if (theme.palette.status) return theme.palette.status;
  const pick = (c) => ({ fg: c.dark, bg: alpha(c.main, 0.12), solid: c.main });
  return {
    info: pick(theme.palette.info),
    success: pick(theme.palette.success),
    warning: pick(theme.palette.warning),
    danger: pick(theme.palette.error),
    neutral: {
      fg: theme.palette.text.secondary,
      bg: theme.palette.action.selected,
      solid: theme.palette.grey[500],
    },
  };
}

// Chip sizes per density. "compact" is the app-wide 90% scale; "classic" is
// the pre-density size that <ClassicDensity> (projects list, loaders) keeps.
function chipSize([height, padX]) {
  return {
    height,
    [`& .${chipClasses.label}`]: { paddingLeft: padX, paddingRight: padX },
  };
}

const SIZES = {
  compact: {
    small: [18, 4],
    medium: [22, 6],
    font: [10, "14px"],
    icon: [11, 4],
    deleteIcon: 13,
  },
  classic: {
    small: [20, 6],
    medium: [24, 8],
    font: [11, "16px"],
    icon: [12, 6],
    deleteIcon: 14,
  },
};

export function chip(theme, density = "compact") {
  const sizes = SIZES[density];
  const palette = statusPalette(theme);
  const borderDefault = theme.palette.border?.default || theme.palette.divider;
  const muted = theme.palette.background.muted || theme.palette.action.selected;

  const rootStyles = (ownerState) => {
    const outlinedVariant = ownerState.variant === "outlined";
    const role = STATUS[ownerState.color];
    const status = role ? palette[role] : palette.neutral;
    const isNeutral = !role;
    // A clickable neutral chip goes one step darker on hover (action.selected).
    // Themes built without the design-system palette use action.selected as the
    // resting fill (statusPalette above), so they use action.hover instead and
    // the hover is never the same colour as the resting chip.
    const neutralHover =
      status.bg === theme.palette.action.selected
        ? theme.palette.action.hover
        : theme.palette.action.selected;

    const tone = {
      color: isNeutral ? theme.palette.text.secondary : status.fg,
      backgroundColor: outlinedVariant && isNeutral ? "transparent" : status.bg,
      border:
        outlinedVariant && isNeutral
          ? `1px solid ${borderDefault}`
          : "1px solid transparent",
      ...(ownerState.clickable && {
        "&:hover": {
          backgroundColor: isNeutral ? neutralHover : alpha(status.solid, 0.18),
        },
      }),
      [`& .${chipClasses.icon}`]: {
        color: isNeutral ? theme.palette.action.active : status.fg,
      },
      [`& .${chipClasses.avatar}`]: {
        color: theme.palette.text.secondary,
        backgroundColor: muted,
      },
    };

    const size =
      ownerState.size === "small"
        ? chipSize(sizes.small)
        : chipSize(sizes.medium);

    return [
      {
        fontSize: sizes.font[0],
        lineHeight: sizes.font[1],
        fontWeight: 500,
        borderRadius: 4,
        [`& .${chipClasses.icon}`]: {
          width: sizes.icon[0],
          height: sizes.icon[0],
          marginLeft: sizes.icon[1],
          marginRight: -2,
        },
        [`& .${chipClasses.deleteIcon}`]: {
          width: sizes.deleteIcon,
          height: sizes.deleteIcon,
          marginRight: 4,
          opacity: 0.6,
          color: "currentColor",
          "&:hover": { opacity: 1, color: "currentColor" },
        },
      },
      tone,
      size,
      {
        [`&.${chipClasses.disabled}`]: {
          opacity: 1,
          color: theme.palette.text.disabled,
          backgroundColor: theme.palette.action.disabledBackground,
          borderColor: "transparent",
        },
      },
    ];
  };

  return {
    MuiChip: {
      styleOverrides: {
        root: ({ ownerState }) => rootStyles(ownerState),
      },
    },
  };
}

export { COLORS };
