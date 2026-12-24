import { alpha } from "@mui/material/styles";
import { buttonClasses } from "@mui/material/Button";

// ----------------------------------------------------------------------

const COLORS = ["primary", "secondary", "info", "success", "warning", "error"];

// Button sizes per density. "compact" is the app-wide 90% scale; "classic" is
// the pre-density size that <ClassicDensity> (projects list, loaders) keeps.
// Each size: [height, fontSize, lineHeight, paddingX, text-variant paddingX].
const SIZES = {
  compact: {
    small: [26, 10, "14px", 8, 6],
    medium: [28, 11, "16px", 10, 6],
    large: [32, 11, "16px", 12, 8],
    icon: 14,
    iconGap: 4,
    iconButtonMediumPadding: 4,
  },
  classic: {
    small: [28, 11, "16px", 10, 8],
    medium: [32, 12, "18px", 12, 8],
    large: [36, 12, "18px", 14, 10],
    icon: 16,
    iconGap: 6,
    iconButtonMediumPadding: 6,
  },
};

// ----------------------------------------------------------------------

// Small and medium zero the vertical padding; large keeps MUI's.
function sizeStyle(
  [height, fontSize, lineHeight, padX, textPadX],
  textVariant,
  zeroY = true,
) {
  return {
    height,
    fontSize,
    lineHeight,
    paddingLeft: padX,
    paddingRight: padX,
    ...(zeroY && { paddingTop: 0, paddingBottom: 0 }),
    ...(textVariant && { paddingLeft: textPadX, paddingRight: textPadX }),
  };
}

export function button(theme, density = "compact") {
  const sizes = SIZES[density];
  const lightMode = theme.palette.mode === "light";

  const rootStyles = (ownerState) => {
    const inheritColor = ownerState.color === "inherit";

    const containedVariant = ownerState.variant === "contained";

    const outlinedVariant = ownerState.variant === "outlined";

    const textVariant = ownerState.variant === "text";

    const softVariant = ownerState.variant === "soft";

    const smallSize = ownerState.size === "small";

    const mediumSize = ownerState.size === "medium";

    const largeSize = ownerState.size === "large";

    const defaultStyle = {
      borderRadius: theme.shape.borderRadius,
      textTransform: "none",
      minWidth: 0,
      ...(inheritColor && {
        // CONTAINED
        // DS v0.2.5 Decision D1: in light mode default contained buttons must
        // never fall back to charcoal grey[800] — use the DS primary token
        // (#7857FC / #FFFFFF). Dark mode keeps monochrome white primary fill.
        ...(containedVariant && {
          color: lightMode
            ? theme.palette.primary.contrastText
            : theme.palette.grey[800],
          backgroundColor: lightMode
            ? theme.palette.primary.main
            : theme.palette.common.white,
          "&:hover": {
            backgroundColor: lightMode
              ? theme.palette.primary.dark
              : theme.palette.grey[400],
          },
        }),
        // OUTLINED: the DS secondary button, same as every other outlined
        // button — hairline border.default, never the text colour.
        ...(outlinedVariant && {
          borderColor: `${theme.palette.border.default} !important`,
          color: theme.palette.text.primary,
          backgroundColor: theme.palette.background.paper,
          "&:hover": {
            borderColor: `${theme.palette.border.strong} !important`,
            backgroundColor: theme.palette.action.hover,
          },
          "& .MuiButton-startIcon, & .MuiButton-endIcon": {
            color: theme.palette.action.active,
            "& .svg-color": { color: theme.palette.action.active },
          },
          "&.Mui-disabled": {
            borderColor: "transparent",
            backgroundColor: theme.palette.action.disabledBackground,
            color: theme.palette.text.disabled,
            "& .MuiButton-startIcon, & .MuiButton-endIcon": {
              color: theme.palette.text.disabled,
              "& .svg-color, & svg": {
                color: theme.palette.text.disabled,
              },
            },
          },
        }),
        // TEXT
        ...(textVariant && {
          "&:hover": {
            backgroundColor: theme.palette.action.hover,
          },
        }),
        // SOFT
        ...(softVariant && {
          color: theme.palette.text.primary,
          backgroundColor: alpha(theme.palette.grey[500], 0.08),
          "&:hover": {
            backgroundColor: alpha(theme.palette.grey[500], 0.24),
          },
        }),
      }),
      // ...(outlinedVariant && {
      //   "&:hover": {
      //     borderColor: "currentColor",
      //     boxShadow: "0 0 0 0.5px currentColor",
      //   },
      // }),
      "& .MuiButton-startIcon, & .MuiButton-endIcon": {
        // height: theme.spacing(2),
        // width: theme.spacing(2),
        marginLeft: 0,
        marginRight: sizes.iconGap,
        "& .svg-color": { height: sizes.icon, width: sizes.icon },
        "& svg": { height: sizes.icon, width: sizes.icon },
      },
      "&.Mui-disabled": {
        "& .MuiButton-startIcon, & .MuiButton-endIcon": {
          color: theme.palette.action.disabled,
          "& .svg-color, & svg": {
            color: theme.palette.action.disabled,
          },
        },
      },
    };

    // Future AGI Design System: one purple main button per view; outlined and
    // text buttons are neutral (secondary / ghost); no coloured glow on hover.
    const neutral = !["error", "warning", "success", "info"].includes(
      ownerState.color,
    );
    const colorStyle = COLORS.map((color) => ({
      ...(ownerState.color === color && {
        // CONTAINED
        ...(containedVariant && {
          boxShadow: "none",
          "&:hover": {
            boxShadow: "none",
            backgroundColor: theme.palette[color].dark,
          },
        }),
        // OUTLINED: neutral secondary button
        ...(outlinedVariant &&
          neutral && {
            color: theme.palette.text.primary,
            borderColor: theme.palette.border.default,
            backgroundColor: theme.palette.background.paper,
            "&:hover": {
              borderColor: theme.palette.border.strong,
              backgroundColor: theme.palette.action.hover,
            },
            "& .MuiButton-startIcon, & .MuiButton-endIcon": {
              color: theme.palette.action.active,
            },
          }),
        ...(outlinedVariant &&
          !neutral && {
            borderColor:
              theme.palette.status?.[color === "error" ? "danger" : color]
                ?.border,
            "&:hover": { backgroundColor: theme.palette.action.hover },
          }),
        // TEXT: neutral ghost button
        ...(textVariant &&
          neutral && {
            color: theme.palette.text.secondary,
            "&:hover": {
              color: theme.palette.text.primary,
              backgroundColor: theme.palette.action.hover,
            },
          }),
        // SOFT
        ...(softVariant && {
          color: theme.palette[color].dark,
          backgroundColor: theme.palette[color].lighter,
          "&:hover": {
            backgroundColor: alpha(theme.palette[color].main, 0.16),
          },
        }),
      }),
    }));

    const disabledState = {
      [`&.${buttonClasses.disabled}`]: {
        ...((containedVariant || softVariant) && {
          backgroundColor: theme.palette.action.disabledBackground,
          color: theme.palette.text.disabled,
          borderColor: "transparent",
        }),
        ...(outlinedVariant && {
          backgroundColor: theme.palette.action.disabledBackground,
          borderColor: "transparent",
          color: theme.palette.text.disabled,
        }),
      },
    };

    // Sizes per density (SIZES above), label at 500.
    const size = {
      fontWeight: 500,
      boxShadow: "none",
      ...(smallSize && sizeStyle(sizes.small, textVariant)),
      ...(mediumSize && sizeStyle(sizes.medium, textVariant)),
      ...(largeSize && sizeStyle(sizes.large, textVariant, false)),
      "@media (max-width: 600px) and (pointer: coarse)": {
        minHeight: 44,
        minWidth: 44,
      },
    };

    // Every neutral outlined button (primary, secondary, inherit, default)
    // is the DS secondary button: hairline border, never purple or the text
    // colour. Applied last so it wins over MUI's own outlined colours.
    const outlinedNeutral = outlinedVariant &&
      neutral && {
        color: theme.palette.text.primary,
        borderColor: theme.palette.border.default,
        backgroundColor: theme.palette.background.paper,
        "&:hover": {
          borderColor: theme.palette.border.strong,
          backgroundColor: theme.palette.action.hover,
        },
      };

    return [
      defaultStyle,
      ...colorStyle,
      disabledState,
      size,
      outlinedNeutral || {},
    ];
  };

  return {
    // Design system icon button: a 6px-rounded square, not a circle; hover
    // and focus come from the same tokens as ghost buttons.
    MuiIconButton: {
      styleOverrides: {
        root: {
          borderRadius: 6,
          "&:hover": { backgroundColor: theme.palette.action.hover },
          "&.Mui-focusVisible": {
            outline: `2px solid ${theme.palette.border.focus}`,
            outlineOffset: -2,
          },
          "@media (max-width: 600px) and (pointer: coarse)": {
            minWidth: 44,
            minHeight: 44,
          },
        },
        sizeSmall: { padding: 4 },
        sizeMedium: { padding: sizes.iconButtonMediumPadding },
      },
    },
    MuiButton: {
      styleOverrides: {
        // Button labels never wrap onto two lines.
        root: ({ ownerState }) => [
          { whiteSpace: "nowrap" },
          ...rootStyles(ownerState),
        ],
      },
    },
  };
}
