import type { Theme } from "@mui/material/styles";

/**
 * Design system link override: MUI Link defaults to `color="primary"`, whose
 * dark-mode token (`#EFEFF1`) is identical to body text. Use the semantic
 * `text.link` token (`#573FCC` in Light, `#B8AFFF` in Dark) for default links
 * while preserving explicit colors like `inherit` or `text.secondary`.
 */
export function link(theme: Theme) {
  const paletteText = theme.palette.text as typeof theme.palette.text & {
    link?: string;
  };
  const linkColor = paletteText?.link || theme.palette.primary.main;

  return {
    MuiLink: {
      defaultProps: {
        underline: "hover" as const,
      },
      styleOverrides: {
        root: ({ ownerState }: { ownerState?: { color?: string } }) => ({
          ...((!ownerState?.color || ownerState.color === "primary") && {
            color: linkColor,
            textDecorationColor: linkColor,
          }),
        }),
      },
    },
  };
}
